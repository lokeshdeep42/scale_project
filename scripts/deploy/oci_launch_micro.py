"""Launch the Always Free AMD micro VM (1 OCPU / 1 GB) as a fallback while A1 capacity is scarce.

    python scripts/deploy/oci_launch_micro.py               # retries every ~60-90 s for up to 1 h

Same setup as ``oci_launch_a1.py`` (whose network and IP helpers it reuses): OCI SDK, API key in ``~/.oci/config``,
home region only.  Free-tier guard rails: only VM.Standard.E2.1.Micro (Always Free allows two), 50 GB boot volume.
Uses the Ubuntu 24.04 *Minimal* image, which leaves more of the 1 GB of RAM for the app.  Idempotent: stops at once
if an instance called ``starr-copilot-micro`` exists.  On success it writes ``~/.oci/starr_micro.json``.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import oci
from oci.core import models as m

from oci_launch_a1 import ensure_network, log, public_ip

NAME = "starr-copilot-micro"
SHAPE = "VM.Standard.E2.1.Micro"
FREE_MICROS, BOOT_GB = 2, 50
STATE_FILE = Path.home() / ".oci" / "starr_micro.json"


def ubuntu_image(compute: oci.core.ComputeClient, comp: str) -> m.Image:
    imgs = compute.list_images(comp, operating_system="Canonical Ubuntu", operating_system_version="24.04",
                               shape=SHAPE, sort_by="TIMECREATED", sort_order="DESC").data
    imgs = [i for i in imgs if "minimal" in i.display_name.lower()] or imgs
    if not imgs:
        sys.exit("no Ubuntu 24.04 image for E2.1.Micro found")
    return imgs[0]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default="DEFAULT")
    ap.add_argument("--ssh-key", default=str(Path.home() / ".ssh" / "oci_starr.pub"))
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--hours", type=float, default=1.0)
    args = ap.parse_args()

    config = oci.config.from_file(profile_name=args.profile)
    oci.config.validate_config(config)
    comp = config["tenancy"]
    ssh_pub = Path(args.ssh_key).read_text(encoding="utf-8").strip()

    identity = oci.identity.IdentityClient(config)
    home = next(r.region_name for r in identity.list_region_subscriptions(comp).data if r.is_home_region)
    if config["region"] != home:
        sys.exit(f"config region {config['region']} is not the home region {home}")

    compute = oci.core.ComputeClient(config)
    net = oci.core.VirtualNetworkClient(config)

    alive = [i for i in compute.list_instances(comp).data if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
    mine = [i for i in alive if i.display_name == NAME]
    if mine:
        log(f"instance {NAME} already exists ({mine[0].lifecycle_state}): {mine[0].id}")
        log(f"public IP: {public_ip(compute, net, comp, mine[0].id)}")
        return 0
    if sum(i.shape == SHAPE for i in alive) >= FREE_MICROS:
        sys.exit(f"{FREE_MICROS} micro VMs already exist; another would leave the Always Free allowance")

    ads = [a.name for a in identity.list_availability_domains(comp).data]
    subnet_id = ensure_network(net, comp)
    image = ubuntu_image(compute, comp)
    log(f"region {home}, ADs {ads}, image {image.display_name}")

    deadline = time.time() + args.hours * 3600
    attempt = 0
    while time.time() < deadline:
        for ad in ads:
            attempt += 1
            details = m.LaunchInstanceDetails(
                availability_domain=ad, compartment_id=comp, display_name=NAME, shape=SHAPE,
                source_details=m.InstanceSourceViaImageDetails(image_id=image.id, boot_volume_size_in_gbs=BOOT_GB),
                create_vnic_details=m.CreateVnicDetails(subnet_id=subnet_id, assign_public_ip=True),
                metadata={"ssh_authorized_keys": ssh_pub})
            try:
                inst = compute.launch_instance(details, retry_strategy=oci.retry.NoneRetryStrategy()).data
            except oci.exceptions.ServiceError as e:
                text = f"{e.status} {e.code}: {e.message}"
                if "capacity" in (e.message or "").lower():
                    log(f"attempt {attempt}: {ad} out of capacity")
                    continue
                if e.status == 429:
                    log(f"attempt {attempt}: rate limited, backing off 2 min")
                    time.sleep(120)
                    continue
                if e.status in (500, 502, 503, 504):
                    log(f"attempt {attempt}: transient {text}")
                    continue
                log(f"attempt {attempt}: fatal {text}")
                return 2
            except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout) as e:
                log(f"attempt {attempt}: network error {e!r}")
                continue

            log(f"LAUNCHED {inst.id} in {ad}; waiting for RUNNING")
            oci.wait_until(compute, compute.get_instance(inst.id), "lifecycle_state", "RUNNING", max_wait_seconds=900)
            ip = public_ip(compute, net, comp, inst.id)
            STATE_FILE.write_text(json.dumps({
                "instance_id": inst.id, "public_ip": ip, "shape": SHAPE, "ocpus": 1, "memory_gb": 1,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, indent=2), encoding="utf-8")
            log(f"RUNNING. public IP {ip}  ->  ssh -i ~/.ssh/oci_starr ubuntu@{ip}")
            return 0
        time.sleep(args.interval + random.uniform(0, 30))
    log("gave up: deadline reached without capacity")
    return 1


if __name__ == "__main__":
    sys.exit(main())
