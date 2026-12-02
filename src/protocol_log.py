from datetime import datetime


def protocol_log(channel, message):
    stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
    print(f"{channel} {stamp} {message}", flush=True)
