"""Launch the Always Free Ampere A1 VM for the copilot, retrying while the region is out of capacity.

    python scripts/deploy/oci_launch_a1.py                      # 2 OCPU / 12 GB, then 1 / 6, every ~60-90 s for 12 h
    python scripts/deploy/oci_launch_a1.py --hours 4 --shapes 2:12

Needs the OCI Python SDK (``pip install oci``) and an API key in ``~/.oci/config``.  Idempotent: re-running reuses the
``starr-vcn`` network and stops at once if an instance called ``starr-copilot`` already exists.

Free-tier guard rails (the script refuses anything else):
  * only VM.Standard.A1.Flex, at most 4 OCPU / 24 GB in total, 50 GB boot volume (Always Free allows 200 GB);
  * only in the tenancy's home region (Always Free A1 capacity exists only there).

It creates, once: a VCN (10.0.0.0/16), an internet gateway, a default route to it, ingress TCP 80/443 on the default
security list (22 is there by default), and a public subnet (10.0.0.0/24).  The instance gets an ephemeral public IP.
On success it prints the public IP and writes ``~/.oci/starr_instance.json``.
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

NAME = "starr-copilot"
VCN_NAME = "starr-vcn"
SHAPE = "VM.Standard.A1.Flex"
FREE_OCPUS, FREE_MEM_GB, BOOT_GB = 4, 24, 50
STATE_FILE = Path.home() / ".oci" / "starr_instance.json"


def log(msg: str) -> None:
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {msg}", flush=True)


def parse_shapes(spec: str) -> list[tuple[float, float]]:
    shapes = []
    for part in spec.split(","):
        o, g = part.split(":")
        o, g = float(o), float(g)
        if o > FREE_OCPUS or g > FREE_MEM_GB:
            sys.exit(f"refusing {o} OCPU / {g} GB: above the Always Free A1 limit of {FREE_OCPUS} / {FREE_MEM_GB}")
        shapes.append((o, g))
    return shapes


def ensure_network(net: oci.core.VirtualNetworkClient, comp: str) -> str:
    """Return the id of a public subnet, creating the VCN pieces that are missing."""
    vcns = [v for v in net.list_vcns(comp, display_name=VCN_NAME).data if v.lifecycle_state == "AVAILABLE"]
    if vcns:
        vcn = vcns[0]
        log(f"reusing VCN {vcn.id}")
    else:
        log("creating VCN")
        vcn = net.create_vcn(m.CreateVcnDetails(compartment_id=comp, display_name=VCN_NAME,
                                                cidr_blocks=["10.0.0.0/16"], dns_label="starrvcn")).data
        vcn = oci.wait_until(net, net.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE").data

    igws = net.list_internet_gateways(comp, vcn_id=vcn.id).data
    igw = igws[0] if igws else net.create_internet_gateway(m.CreateInternetGatewayDetails(
        compartment_id=comp, vcn_id=vcn.id, is_enabled=True, display_name="starr-igw")).data
    if not igws:
        igw = oci.wait_until(net, net.get_internet_gateway(igw.id), "lifecycle_state", "AVAILABLE").data
        log("created internet gateway")

    rt = net.get_route_table(vcn.default_route_table_id).data
    if not any(r.destination == "0.0.0.0/0" for r in rt.route_rules):
        net.update_route_table(rt.id, m.UpdateRouteTableDetails(route_rules=rt.route_rules + [m.RouteRule(
            destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id=igw.id)]))
        log("added default route to the internet gateway")

    sl = net.get_security_list(vcn.default_security_list_id).data
    have = {r.tcp_options.destination_port_range.min for r in sl.ingress_security_rules
            if r.protocol == "6" and r.tcp_options and r.tcp_options.destination_port_range}
    add = [m.IngressSecurityRule(protocol="6", source="0.0.0.0/0", source_type="CIDR_BLOCK",
                                 tcp_options=m.TcpOptions(destination_port_range=m.PortRange(min=p, max=p)))
           for p in (80, 443) if p not in have]
    if add:
        net.update_security_list(sl.id, m.UpdateSecurityListDetails(
            ingress_security_rules=sl.ingress_security_rules + add, egress_security_rules=sl.egress_security_rules))
        log(f"opened ingress TCP {[r.tcp_options.destination_port_range.min for r in add]}")

    subnets = [s for s in net.list_subnets(comp, vcn_id=vcn.id).data if s.lifecycle_state == "AVAILABLE"]
    if subnets:
        return subnets[0].id
    sn = net.create_subnet(m.CreateSubnetDetails(
        compartment_id=comp, vcn_id=vcn.id, display_name="starr-public", cidr_block="10.0.0.0/24", dns_label="pub",
        prohibit_public_ip_on_vnic=False, route_table_id=vcn.default_route_table_id,
        security_list_ids=[vcn.default_security_list_id])).data
    sn = oci.wait_until(net, net.get_subnet(sn.id), "lifecycle_state", "AVAILABLE").data
    log("created public subnet")
    return sn.id


def ubuntu_image(compute: oci.core.ComputeClient, comp: str) -> m.Image:
    imgs = compute.list_images(comp, operating_system="Canonical Ubuntu", operating_system_version="24.04",
                               shape=SHAPE, sort_by="TIMECREATED", sort_order="DESC").data
    imgs = [i for i in imgs if "minimal" not in i.display_name.lower()] or imgs
    if not imgs:
        sys.exit("no Ubuntu 24.04 image for A1.Flex found")
    return imgs[0]


def public_ip(compute, net, comp: str, instance_id: str) -> str | None:
    for att in compute.list_vnic_attachments(comp, instance_id=instance_id).data:
        ip = net.get_vnic(att.vnic_id).data.public_ip
        if ip:
            return ip
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default="DEFAULT")
    ap.add_argument("--ssh-key", default=str(Path.home() / ".ssh" / "oci_starr.pub"))
    ap.add_argument("--shapes", default="2:12,1:6", help="OCPU:GB pairs tried in order each round")
    ap.add_argument("--interval", type=int, default=60, help="seconds between rounds (plus 0-30 s jitter)")
    ap.add_argument("--hours", type=float, default=12.0)
    args = ap.parse_args()

    shapes = parse_shapes(args.shapes)
    config = oci.config.from_file(profile_name=args.profile)
    oci.config.validate_config(config)
    comp = config["tenancy"]  # root compartment
    ssh_pub = Path(args.ssh_key).read_text(encoding="utf-8").strip()

    identity = oci.identity.IdentityClient(config)
    home = next(r.region_name for r in identity.list_region_subscriptions(comp).data if r.is_home_region)
    if config["region"] != home:
        sys.exit(f"config region {config['region']} is not the home region {home}; Always Free A1 runs only in {home}")

    compute = oci.core.ComputeClient(config)
    net = oci.core.VirtualNetworkClient(config)

    live = [i for i in compute.list_instances(comp, display_name=NAME).data
            if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
    if live:
        log(f"instance {NAME} already exists ({live[0].lifecycle_state}): {live[0].id}")
        ip = public_ip(compute, net, comp, live[0].id)
        log(f"public IP: {ip}")
        return 0

    used_ocpus = sum(i.shape_config.ocpus for i in compute.list_instances(comp).data
                     if i.shape == SHAPE and i.lifecycle_state not in ("TERMINATED", "TERMINATING"))
    if used_ocpus + max(o for o, _ in shapes) > FREE_OCPUS:
        sys.exit(f"{used_ocpus} A1 OCPUs already in use; launching more would leave the Always Free allowance")

    ads = [a.name for a in identity.list_availability_domains(comp).data]
    subnet_id = ensure_network(net, comp)
    image = ubuntu_image(compute, comp)
    log(f"region {home}, ADs {ads}, image {image.display_name}")

    deadline = time.time() + args.hours * 3600
    attempt = 0
    while time.time() < deadline:
        for ad in ads:
            for ocpus, mem in shapes:
                attempt += 1
                details = m.LaunchInstanceDetails(
                    availability_domain=ad, compartment_id=comp, display_name=NAME, shape=SHAPE,
                    shape_config=m.LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=mem),
                    source_details=m.InstanceSourceViaImageDetails(image_id=image.id, boot_volume_size_in_gbs=BOOT_GB),
                    create_vnic_details=m.CreateVnicDetails(subnet_id=subnet_id, assign_public_ip=True),
                    metadata={"ssh_authorized_keys": ssh_pub})
                try:
                    inst = compute.launch_instance(details, retry_strategy=oci.retry.NoneRetryStrategy()).data
                except oci.exceptions.ServiceError as e:
                    text = f"{e.status} {e.code}: {e.message}"
                    if "capacity" in (e.message or "").lower():
                        log(f"attempt {attempt}: {ad} {ocpus:g}/{mem:g} out of capacity")
                        continue
                    if e.status == 429:
                        log(f"attempt {attempt}: rate limited, backing off 5 min")
                        time.sleep(300)
                        continue
                    if e.status in (500, 502, 503, 504):
                        log(f"attempt {attempt}: transient {text}")
                        continue
                    log(f"attempt {attempt}: fatal {text}")
                    return 2
                except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout) as e:
                    log(f"attempt {attempt}: network error {e!r}")
                    continue

                log(f"LAUNCHED {inst.id} ({ocpus:g} OCPU / {mem:g} GB) in {ad}; waiting for RUNNING")
                oci.wait_until(compute, compute.get_instance(inst.id), "lifecycle_state", "RUNNING", max_wait_seconds=900)
                ip = public_ip(compute, net, comp, inst.id)
                STATE_FILE.write_text(json.dumps({
                    "instance_id": inst.id, "public_ip": ip, "shape": SHAPE, "ocpus": ocpus, "memory_gb": mem,
                    "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, indent=2), encoding="utf-8")
                log(f"RUNNING. public IP {ip}  ->  ssh -i ~/.ssh/oci_starr ubuntu@{ip}")
                return 0
        time.sleep(args.interval + random.uniform(0, 30))
    log("gave up: deadline reached without capacity")
    return 1


if __name__ == "__main__":
    sys.exit(main())
