"""Small, sequential TAP queries and exact Galactic HEALPix accumulation."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import time
from email.utils import parsedate_to_datetime
import re
import xml.etree.ElementTree as ET

import astropy.units as u
from astropy.table import Table
from astropy_healpix import HEALPix
import numpy as np
import requests

PROFILES = {
    "dr3": {"label": "Gaia DR3 · ESA archive", "endpoint": "https://gea.esac.esa.int/",
            "tap": "https://gea.esac.esa.int/tap-server/tap", "table": "gaiadr3.gaia_source", "schema": "gaiadr3"},
    "dr3-aip": {"label": "Gaia DR3 · AIP mirror", "endpoint": "https://gaia.aip.de/",
            "tap": "https://gaia.aip.de/tap", "table": "gaiadr3.gaia_source", "schema": "gaiadr3"},
    "public": {"label": "Gaia DR4 · ESA archive", "endpoint": "https://gea.esac.esa.int/",
               "tap": "https://gea.esac.esa.int/tap-server/tap", "table": "gaiadr4.gaia_source", "schema": "gaiadr4"},
}
FIELDS = "source_id,l,b,phot_g_mean_mag,phot_bp_mean_mag,phot_rp_mean_mag"
MAX_ROWS = 20000
MAP_NSIDE = 32


class CatalogueError(RuntimeError):
    pass


class ArchiveUnavailable(CatalogueError):
    pass


class ArchiveBusy(ArchiveUnavailable):
    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after

    @classmethod
    def from_response(cls, response):
        value = response.headers.get("Retry-After")
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            try:
                seconds = parsedate_to_datetime(value).timestamp() - time.time()
            except (TypeError, ValueError, AttributeError, OverflowError):
                seconds = 30
        seconds = max(1, seconds) if math.isfinite(seconds) else 30
        body = str(response.text).lower()
        match = re.search(r"queue\s*\((\d+)\)", body)
        if "queue" in body:
            label = "Anonymous archive job queue is full" if "anonymous" in body else "Archive job queue is full"
            if match:
                label += " (" + match[1] + " jobs)"
        else:
            label = "Archive is limiting requests"
        return cls(label + f" · HTTP 429 · retrying in {seconds:g} s", seconds)


def check_rate_limit(response):
    if response.status_code == 429:
        raise ArchiveBusy.from_response(response)


def tile_bounds(order, pixel):
    if not 0 <= order <= 12 or not 0 <= pixel < 12 * 4 ** order:
        raise ValueError("Invalid NESTED HEALPix partition")
    scale = 1 << (59 - 2 * order)
    return pixel * scale, (pixel + 1) * scale


def tile_query(table, order, pixel, magnitude, count=1):
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*\.[a-zA-Z_][a-zA-Z0-9_]*", table):
        raise ValueError("Invalid catalogue table")
    if count not in (1, 2) or (count == 2 and pixel % 2):
        raise ValueError("Queries cover one tile or two adjacent sibling tiles")
    low, _ = tile_bounds(order, pixel)
    _, high = tile_bounds(order, pixel + count - 1)
    return (f"SELECT TOP {MAX_ROWS * count + 1} {FIELDS} FROM {table} "
            f"WHERE source_id >= {low} AND source_id < {high} "
            f"AND phot_g_mean_mag <= {float(magnitude):.6f}")


def parse_votable(payload):
    if payload[:2] == b"\x1f\x8b":
        payload = gzip.decompress(payload)
    try:
        document = ET.fromstring(payload)
    except ET.ParseError:
        raise ArchiveUnavailable("Archive returned a non-VOTable response.") from None
    if document.tag.rsplit("}", 1)[-1] != "VOTABLE":
        raise ArchiveUnavailable("Archive returned a non-VOTable response.")
    statuses = [n.get("value", "").upper() for n in document.iter()
                if n.tag.rsplit("}", 1)[-1] == "INFO" and n.get("name", "").upper() == "QUERY_STATUS"]
    if not statuses or "ERROR" in statuses:
        raise CatalogueError("Archive rejected the TAP query; no partial result accepted.")
    overflow = "OVERFLOW" in statuses
    try:
        table = Table.read(io.BytesIO(payload), format="votable", use_names_over_ids=True)
    except Exception:
        raise CatalogueError("Could not validate the archive VOTable.") from None
    table.rename_columns(table.colnames, [x.lower() for x in table.colnames])
    return table, overflow


def accumulate(table, order, pixel, magnitude):
    required = set(FIELDS.split(","))
    if not required.issubset(table.colnames):
        raise CatalogueError("Catalogue response is missing required columns.")
    ids = np.asarray(table["source_id"])
    low, high = tile_bounds(order, pixel)
    if ids.dtype.kind not in "iu" or len(np.unique(ids)) != len(ids):
        raise CatalogueError("Source IDs must be unique exact integers.")
    if np.any(ids < low) or np.any(ids >= high):
        raise CatalogueError("Source IDs fall outside the requested partition.")
    values = lambda name: np.asarray(np.ma.asarray(table[name], dtype=float).filled(np.nan))
    mag = values("phot_g_mean_mag")
    if np.any(~np.isfinite(mag)) or np.any(mag > magnitude):
        raise CatalogueError("Returned sources fail the magnitude selection.")
    lon, lat = values("l"), values("b")
    good = np.isfinite(lon) & np.isfinite(lat) & (np.abs(lat) <= 90)
    colour = values("phot_bp_mean_mag") - values("phot_rp_mean_mag")
    hp = HEALPix(nside=MAP_NSIDE, order="nested", frame="galactic")
    pix = hp.lonlat_to_healpix(lon[good] * u.deg, lat[good] * u.deg)
    counts = np.bincount(pix, minlength=hp.npix)
    coloured = good & np.isfinite(colour)
    cpix = hp.lonlat_to_healpix(lon[coloured] * u.deg, lat[coloured] * u.deg)
    cc = np.bincount(cpix, minlength=hp.npix)
    cs = np.bincount(cpix, weights=colour[coloured], minlength=hp.npix)
    used = np.flatnonzero(counts)
    return {"sources": len(table), "mapped": int(good.sum()), "coloured": int(coloured.sum()),
            "pixels": used.tolist(), "counts": counts[used].tolist(),
            "colour_counts": cc[used].tolist(), "colour_sums": cs[used].tolist()}


def projection_lookup(width=1400, height=700):
    """Inverse Mollweide; Galactic longitude increases to the left."""
    x = ((np.arange(width) + 0.5) / width * 2 - 1) * 2 * np.sqrt(2)
    y = (1 - (np.arange(height) + 0.5) / height * 2) * np.sqrt(2)
    xx, yy = np.meshgrid(x, y)
    theta = np.arcsin(np.clip(yy / np.sqrt(2), -1, 1))
    longitude = np.pi * xx / (2 * np.sqrt(2) * np.cos(theta))
    latitude = np.arcsin(np.clip((2 * theta + np.sin(2 * theta)) / np.pi, -1, 1))
    good = np.abs(longitude) <= np.pi
    lookup = np.full((height, width), 0xffffffff, dtype="<u4")
    hp = HEALPix(nside=MAP_NSIDE, order="nested", frame="galactic")
    lookup[good] = hp.lonlat_to_healpix((-longitude[good]) * u.rad, latitude[good] * u.rad)
    return lookup


class TapClient:
    def __init__(self, profile, login=None):
        self.profile = dict(PROFILES[profile])
        self.kind = profile
        self.login = login if self.profile["tap"] == "https://gea.esac.esa.int/tap-server/tap" else None
        self.authenticated = False
        self.session = requests.Session()
        self.columns = []
        self.cancelled = lambda: False

    def connect(self):
        if self.login is not None:
            self.login.sign_in(self.session, self.profile["tap"])
            self.authenticated = True
        try:
            availability = self.session.get(self.profile["tap"] + "/availability", timeout=(5, 12))
            check_rate_limit(availability)
            ready = availability.status_code == 200 and any(
                n.tag.rsplit("}", 1)[-1] == "available" and (n.text or "").strip().lower() == "true"
                for n in ET.fromstring(availability.content).iter())
        except (requests.RequestException, ET.ParseError):
            ready = False
        if not ready:
            raise CatalogueError("The selected archive is unavailable. Retry later or select Gaia DR3 for testing.")
        q = ("SELECT column_name,datatype FROM TAP_SCHEMA.columns "
             f"WHERE table_name='{self.profile['table']}'")
        table, overflow = self.query(q)
        if overflow:
            raise CatalogueError("Incomplete catalogue metadata.")
        self.columns = [{"name": str(r["column_name"]).lower(), "datatype": str(r["datatype"])} for r in table]
        if not set(FIELDS.split(",")).issubset({c["name"] for c in self.columns}):
            raise CatalogueError("Required catalogue columns unavailable in the selected release.")
        smoke, overflow = self.query(f"SELECT TOP 1 source_id FROM {self.profile['table']}")
        if overflow or len(smoke) != 1 or np.asarray(smoke["source_id"]).dtype.kind not in "iu":
            raise CatalogueError("Catalogue TAP check did not return a valid source ID.")
        return self


    def query(self, query, raw_path=None, max_rows=MAX_ROWS):
        if raw_path is not None:
            from .tap_jobs import fetch_job
            return fetch_job(self.session, self.profile["tap"], query, raw_path, self.cancelled, max_rows=max_rows)
        try:
            response = self.session.post(self.profile["tap"] + "/sync", data={
                "REQUEST": "doQuery", "LANG": "ADQL", "FORMAT": "votable",
                "QUERY": query, "MAXREC": max_rows + 1}, timeout=(5, 35))
            check_rate_limit(response)
            if response.status_code in {400, 422}:
                raise CatalogueError(f"Archive rejected the TAP query (HTTP {response.status_code}).")
            response.raise_for_status()
        except requests.RequestException:
            raise ArchiveUnavailable("TAP request failed or timed out; no result accepted.") from None
        payload = response.content
        table, overflow = parse_votable(payload)
        return table, overflow


    def close(self):
        if self.authenticated:
            try:
                self.login.sign_out(self.session, self.profile["tap"])
            finally:
                self.authenticated = False
        self.session.cookies.clear()
        self.session.close()


    def cache_identity(self, magnitude, order):
        specification = {**self.profile, "magnitude_limit": magnitude, "comparison": "<=",
                         "query_order": order, "map_nside": MAP_NSIDE,
                         "columns_sha256": hashlib.sha256(json.dumps(self.columns, sort_keys=True).encode()).hexdigest(),
                         "partition": "ICRS NESTED HEALPix encoded in exact source_id; map uses actual l,b",
                         "quality_cuts": "none", "classification_cut": "none"}
        key = hashlib.sha256(json.dumps(specification, sort_keys=True).encode()).hexdigest()[:20]
        return key, specification
