import subprocess
import time

import deck_config

RNDIS_CIDR = deck_config.RNDIS_CIDR
RNDIS_IP = deck_config.RNDIS_IP


def ensure_rndis_once():
    try:
        subprocess.run(["ip", "link", "show", "rndis0"], capture_output=True)
        subprocess.run(["ip", "link", "set", "rndis0", "up"], capture_output=True)
        r = subprocess.run(["ip", "addr", "show", "dev", "rndis0"], capture_output=True)
        if RNDIS_IP.encode() not in r.stdout:
            subprocess.run(["ip", "addr", "add", RNDIS_CIDR, "dev", "rndis0"],
                           capture_output=True)
    except Exception:
        pass


def main():
    while True:
        ensure_rndis_once()
        time.sleep(20)


if __name__ == "__main__":
    main()