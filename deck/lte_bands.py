#!/usr/bin/env python3
"""Canonical 3GPP TS 36.101 Table 5.7.3-1 E-UTRA EARFCN band and frequency lookup.

Zero third-party dependencies so it runs directly inside the tablet Python chroot.
Covers standard FDD (normal and inverted duplex), SDL, and TDD bands B1-B48, B66, and B71.
"""

from typing import Dict, NamedTuple, Optional, Tuple, Union


class BandSpec(NamedTuple):
    band: str
    dl_low: int
    dl_high: int
    f_dl_low: float
    f_ul_low: Optional[float]
    duplex: str
    ul_span: Optional[int] = None


# 3GPP TS 36.101 Table 5.7.3-1: E-UTRA channel numbers (downlink EARFCN)
# Ordered monotonically by dl_low; ranges are strictly disjoint.
BAND_TABLE: Tuple[BandSpec, ...] = (
    # FDD bands (B1-B32; B15/B16 reserved; B29/B32 SDL; B13/B14/B20/B24 inverted duplex)
    BandSpec("B1", 0, 599, 2110.0, 1920.0, "FDD"),
    BandSpec("B2", 600, 1199, 1930.0, 1850.0, "FDD"),
    BandSpec("B3", 1200, 1949, 1805.0, 1710.0, "FDD"),
    BandSpec("B4", 1950, 2399, 2110.0, 1710.0, "FDD"),
    BandSpec("B5", 2400, 2649, 869.0, 824.0, "FDD"),
    BandSpec("B6", 2650, 2749, 875.0, 830.0, "FDD"),
    BandSpec("B7", 2750, 3449, 2620.0, 2500.0, "FDD"),
    BandSpec("B8", 3450, 3799, 925.0, 880.0, "FDD"),
    BandSpec("B9", 3800, 4149, 1844.9, 1749.9, "FDD"),
    BandSpec("B10", 4150, 4749, 2110.0, 1710.0, "FDD"),
    BandSpec("B11", 4750, 4949, 1475.9, 1427.9, "FDD"),
    BandSpec("B12", 5010, 5179, 729.0, 699.0, "FDD"),
    BandSpec("B13", 5180, 5279, 746.0, 777.0, "FDD"),
    BandSpec("B14", 5280, 5379, 758.0, 788.0, "FDD"),
    BandSpec("B17", 5730, 5849, 734.0, 704.0, "FDD"),
    BandSpec("B18", 5850, 5999, 860.0, 815.0, "FDD"),
    BandSpec("B19", 6000, 6149, 875.0, 830.0, "FDD"),
    BandSpec("B20", 6150, 6449, 791.0, 832.0, "FDD"),
    BandSpec("B21", 6450, 6599, 1495.9, 1447.9, "FDD"),
    BandSpec("B22", 6600, 7399, 3510.0, 3410.0, "FDD"),
    BandSpec("B23", 7500, 7699, 2180.0, 2000.0, "FDD"),
    BandSpec("B24", 7700, 8039, 1525.0, 1626.5, "FDD"),
    BandSpec("B25", 8040, 8689, 1930.0, 1850.0, "FDD"),
    BandSpec("B26", 8690, 9039, 859.0, 814.0, "FDD"),
    BandSpec("B27", 9040, 9209, 852.0, 807.0, "FDD"),
    BandSpec("B28", 9210, 9659, 758.0, 703.0, "FDD"),
    BandSpec("B29", 9660, 9769, 717.0, None, "SDL"),
    BandSpec("B30", 9770, 9869, 2350.0, 2305.0, "FDD"),
    BandSpec("B31", 9870, 9919, 462.5, 452.5, "FDD"),
    BandSpec("B32", 9920, 10359, 1452.0, None, "SDL"),
    # TDD bands (B33-B48; uplink equals downlink)
    BandSpec("B33", 36000, 36199, 1900.0, 1900.0, "TDD"),
    BandSpec("B34", 36200, 36349, 2010.0, 2010.0, "TDD"),
    BandSpec("B35", 36350, 36949, 1850.0, 1850.0, "TDD"),
    BandSpec("B36", 36950, 37549, 1930.0, 1930.0, "TDD"),
    BandSpec("B37", 37550, 37749, 1910.0, 1910.0, "TDD"),
    BandSpec("B38", 37750, 38249, 2570.0, 2570.0, "TDD"),
    BandSpec("B39", 38250, 38649, 1880.0, 1880.0, "TDD"),
    BandSpec("B40", 38650, 39649, 2300.0, 2300.0, "TDD"),
    BandSpec("B41", 39650, 41589, 2496.0, 2496.0, "TDD"),
    BandSpec("B42", 41590, 43589, 3400.0, 3400.0, "TDD"),
    BandSpec("B43", 43590, 45589, 3600.0, 3600.0, "TDD"),
    BandSpec("B44", 45590, 46589, 703.0, 703.0, "TDD"),
    BandSpec("B45", 46590, 46789, 1447.0, 1447.0, "TDD"),
    BandSpec("B46", 46790, 54539, 5150.0, 5150.0, "TDD"),
    BandSpec("B47", 54540, 55239, 5855.0, 5855.0, "TDD"),
    BandSpec("B48", 55240, 56739, 3550.0, 3550.0, "TDD"),
    # Extended FDD bands: B66 (paired 66436-67135, SDL-only 67136-67335) and B71 (inverted duplex)
    BandSpec("B66", 66436, 67335, 2110.0, 1710.0, "FDD", ul_span=700),
    BandSpec("B71", 68586, 68935, 617.0, 663.0, "FDD"),
)


def _parse_earfcn(earfcn: object) -> Optional[int]:
    if earfcn is None or isinstance(earfcn, bool):
        return None
    if isinstance(earfcn, int):
        return earfcn
    if isinstance(earfcn, float):
        if earfcn != earfcn or not earfcn.is_integer():
            return None
        return int(earfcn)
    if isinstance(earfcn, str):
        s = earfcn.strip()
        if not s:
            return None
        try:
            return int(s, 10)
        except ValueError:
            return None
    return None


def lookup_earfcn(earfcn: object) -> Optional[Dict[str, Union[str, float, None]]]:
    """Resolve a downlink EARFCN to band, dl_mhz, ul_mhz, and duplex mode.

    Returns None for out-of-range or non-numeric inputs.
    """
    e = _parse_earfcn(earfcn)
    if e is None or e < 0:
        return None
    for spec in BAND_TABLE:
        if spec.dl_low <= e <= spec.dl_high:
            offset = e - spec.dl_low
            dl_mhz = round(spec.f_dl_low + 0.1 * offset, 1)
            if spec.duplex == "TDD":
                ul_mhz = dl_mhz
                duplex = "TDD"
            elif spec.duplex == "SDL" or spec.f_ul_low is None:
                ul_mhz = None
                duplex = "SDL"
            elif spec.ul_span is not None and offset >= spec.ul_span:
                ul_mhz = None
                duplex = "SDL"
            else:
                ul_mhz = round(spec.f_ul_low + 0.1 * offset, 1)
                duplex = "FDD"
            return {
                "band": spec.band,
                "dl_mhz": dl_mhz,
                "ul_mhz": ul_mhz,
                "duplex": duplex,
            }
    return None


def band_of(earfcn: object) -> Optional[str]:
    info = lookup_earfcn(earfcn)
    return info["band"] if info else None


def dl_mhz_of(earfcn: object) -> Optional[float]:
    info = lookup_earfcn(earfcn)
    return info["dl_mhz"] if info else None


def ul_mhz_of(earfcn: object) -> Optional[float]:
    info = lookup_earfcn(earfcn)
    return info["ul_mhz"] if info else None


def duplex_of(earfcn: object) -> Optional[str]:
    info = lookup_earfcn(earfcn)
    return info["duplex"] if info else None
