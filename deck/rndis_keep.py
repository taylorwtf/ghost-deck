import subprocess
import time
from server.logging_util import RateLimitedLogger

_LOG = RateLimitedLogger("deck.rndis_keep", interval=60.0)

while True:
    try:
        subprocess.run(["ip", "link", "show", "rndis0"], capture_output=True)
        subprocess.run(["ip", "link", "set", "rndis0", "up"], capture_output=True)
        r = subprocess.run(["ip", "addr", "show", "dev", "rndis0"], capture_output=True)
        if b"10.77.77.2" not in r.stdout:
            subprocess.run(["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"],
                           capture_output=True)
    except (OSError, subprocess.SubprocessError) as exc:
        _LOG.warning("rndis_keep", exc)
    time.sleep(20)