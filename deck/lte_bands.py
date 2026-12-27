"""Shared 3GPP TS 36.101 Table 5.7.3-1 LTE downlink EARFCN band and frequency tables.

Each entry in LTE_BANDS is:
    (band_name, n_offs_dl, n_dl_high, f_dl_low_mhz, duplex_spacing_mhz)

where:
    F_DL = f_dl_low_mhz + 0.1 * (N_DL - n_offs_dl)
    F_UL = F_DL - duplex_spacing_mhz

For TDD bands duplex_spacing_mhz is 0.0 (UL == DL).
For reverse-duplex FDD bands (B13, B14, B20, B71) duplex_spacing_mhz is negative
because uplink lies above downlink.
"""

# 3GPP TS 36.101 Table 5.7.3-1 downlink EARFCN bands
LTE_BANDS = (
    ("B1", 0, 599, 2110.0, 190.0),          # IMT 2100 (FDD)
    ("B2", 600, 1199, 1930.0, 80.0),        # PCS 1900 (FDD)
    ("B3", 1200, 1949, 1805.0, 95.0),       # DCS 1800 (FDD)
    ("B4", 1950, 2399, 2110.0, 400.0),      # AWS-1 (FDD)
    ("B5", 2400, 2649, 869.0, 45.0),        # CLR 850 (FDD)
    ("B7", 2750, 3449, 2620.0, 120.0),      # IMT-E 2600 (FDD)
    ("B8", 3450, 3799, 925.0, 45.0),        # E-GSM 900 (FDD)
    ("B12", 5010, 5179, 729.0, 30.0),       # Lower SMH 700 (FDD)
    ("B13", 5180, 5279, 746.0, -31.0),      # Upper SMH 700 (FDD, UL > DL)
    ("B14", 5280, 5379, 758.0, -30.0),      # Upper SMH 700 FirstNet (FDD, UL > DL)
    ("B17", 5730, 5849, 734.0, 30.0),       # Lower SMH 700 B/C (FDD)
    ("B20", 6150, 6449, 791.0, -41.0),      # EU Digital Dividend 800 (FDD, UL > DL)
    ("B25", 8040, 8689, 1930.0, 80.0),      # Extended PCS 1900 (FDD)
    ("B26", 8690, 9039, 859.0, 45.0),       # Extended CLR 850 (FDD)
    ("B28", 9210, 9659, 758.0, 55.0),       # APT 700 (FDD)
    ("B30", 9770, 9869, 2350.0, 45.0),      # WCS 2300 (FDD)
    ("B38", 37750, 38249, 2570.0, 0.0),     # IMT-E TDD 2600 (TDD)
    ("B41", 39650, 41589, 2496.0, 0.0),     # BRS/EBS TDD 2500 (TDD)
    ("B42", 41590, 43589, 3400.0, 0.0),     # TDD 3500 (TDD)
    ("B43", 43590, 45589, 3600.0, 0.0),     # TDD 3700 (TDD)
    ("B48", 55240, 56739, 3550.0, 0.0),     # CBRS TDD 3600 (TDD)
    ("B66", 66436, 67335, 2110.0, 400.0),   # Extended AWS (FDD)
    ("B71", 68586, 68935, 617.0, -46.0),    # Digital Dividend 600 (FDD, UL > DL)
)

_BAND_BY_NAME = {
    name: (lo, hi, f_low, duplex)
    for name, lo, hi, f_low, duplex in LTE_BANDS
}


def _valid_earfcn(e):
    return not isinstance(e, bool) and isinstance(e, int)


def band_info(earfcn):
    """Return dict with band, dl_mhz, ul_mhz, duplex_mhz for a downlink EARFCN, or None."""
    if not _valid_earfcn(earfcn):
        return None
    for name, lo, hi, f_low, duplex in LTE_BANDS:
        if lo <= earfcn <= hi:
            dl = round(f_low + 0.1 * (earfcn - lo), 1)
            ul = round(dl - duplex, 1)
            return {
                "band": name,
                "dl_mhz": dl,
                "ul_mhz": ul,
                "duplex_mhz": duplex,
            }
    return None


def band_of(earfcn):
    """Return 3GPP band name (e.g. 'B3') for a downlink EARFCN, or None."""
    if not _valid_earfcn(earfcn):
        return None
    for name, lo, hi, _f_low, _duplex in LTE_BANDS:
        if lo <= earfcn <= hi:
            return name
    return None


def earfcn_mhz(earfcn):
    """Return downlink frequency in MHz (rounded to 0.1 MHz) for a downlink EARFCN, or None."""
    if not _valid_earfcn(earfcn):
        return None
    for _name, lo, hi, f_low, _duplex in LTE_BANDS:
        if lo <= earfcn <= hi:
            return round(f_low + 0.1 * (earfcn - lo), 1)
    return None


def band_freq(band, earfcn):
    """Return {'dl': '...', 'ul': '...'} formatted to 0.1 MHz (mirroring UI bandFreq), or None."""
    if not _valid_earfcn(earfcn):
        return None
    spec = _BAND_BY_NAME.get(band)
    if spec is None:
        return None
    lo, _hi, f_low, duplex = spec
    fd = f_low + 0.1 * (earfcn - lo)
    return {"dl": "%.1f" % fd, "ul": "%.1f" % (fd - duplex)}
