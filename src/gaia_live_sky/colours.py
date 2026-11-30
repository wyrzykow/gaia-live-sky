"""Density and mean BP−RP colour mapping in linear light."""
import numpy as np
from matplotlib.colors import LinearSegmentedColormap

COLOUR_LIMITS = (-0.5, 4.5)
SOFTENING = 2.0
PALETTE = LinearSegmentedColormap.from_list(
    "observed_bp_rp", ["#9fbfff", "#dae5ff", "#fff4de", "#ffd093", "#ffa16e", "#fa7862"]
)


def linearize(rgb):
    return np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)


def encode(linear):
    return np.where(linear <= 0.0031308, 12.92 * linear,
                    1.055 * np.maximum(linear, 0) ** (1 / 2.4) - 0.055)


LUMA = np.array([0.2126, 0.7152, 0.0722])
LUMA_MAX = float(np.min(linearize(PALETTE(np.linspace(0, 1, 4096))[:, :3]) @ LUMA))


def rgb_map(count, mean_colour, max_count, contrast=1.0):
    count, mean_colour = np.broadcast_arrays(count, mean_colour)
    position = np.clip((mean_colour - COLOUR_LIMITS[0]) / np.ptp(COLOUR_LIMITS), 0, 1)
    base = linearize(PALETTE(np.nan_to_num(position, nan=0.5))[..., :3])
    base *= (LUMA_MAX / (base @ LUMA))[..., None]
    base = np.where(np.isfinite(mean_colour)[..., None], base, LUMA_MAX)
    intensity = np.arcsinh(count / SOFTENING) / np.arcsinh(max_count / SOFTENING)
    intensity = intensity ** contrast
    rgb = encode(base * intensity[..., None])
    return np.clip(rgb, 0, 1)
