import subprocess
import time

while True:
    try:
        subprocess.run(["ip", "link", "show", "rndis0"], capture_output=True)
        subprocess.run(["ip", "link", "set", "rndis0", "up"], capture_output=True)
        r = subprocess.run(["ip", "addr", "show", "dev", "rndis0"], capture_output=True)
        if b"10.77.77.2" not in r.stdout:
            subprocess.run(["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"],
                           capture_output=True)
    except Exception:
        pass
    time.sleep(20)