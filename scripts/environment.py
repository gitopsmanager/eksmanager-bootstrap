#!/usr/bin/env python3
# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
"""
Steps of environment-network.yml, environment-dns.yml and
environment-cluster-file.yml that are not Terraform.

    validate       check environments/<name>.json: its schema
                   (environments/environment.schema.json) and the rules between
                   its pieces (a private zone needs a VPC, a NAT gateway needs
                   the network, ...)
    prepare        validate, check this unit (network or dns) has what it
                   needs, and write the variables its Terraform reads
    destroy-check  refuse a teardown while something still depends on the
                   unit: a cluster file, a recorded cluster, a zone that still
                   holds records
    record         write the unit's Terraform outputs into
                   environments/<name>.outputs.json; for dns, also add or
                   update the environment's entry in hosted-zones.json
    cluster-file   write clusters/<cluster>.json from the environment's
                   recorded outputs and a few inputs, checked against
                   clusters/cluster.schema.json and create_cluster.py's own
                   validation

An environment is the unit, not a cluster: one file per environment, naming
the workload account and region and a switch for each piece (network, nat,
network.peering, dns.public_zone, dns.private_zone, dns.roles). Off means
bring your own.

Standard library only, as create_cluster.py: nothing is installed per run.
"""
import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common            # noqa: E402
import create_cluster    # noqa: E402

# Each unit's own role in the workload account (aws/modules/stackset,
# enable_environments), assumed from that workflow's sign-in role in shared
# services (terraform/environment-pipeline). Not EKSManagerAdminRole.
WORKLOAD_ROLES = {"network": "EKSManagerEnvironmentNetworkRole", "dns": "EKSManagerEnvironmentDnsRole"}
# The session name the Terraform providers use too: how these sessions read
# in CloudTrail.
SESSION_NAME = "eksmanager-environment"
UNITS = ("network", "dns")
SERVICE_CIDR = "10.244.0.0/24"   # clusters/cluster.schema.json's default
NETWORK_KEYS = ("vpc_id", "vpc_cidr", "availability_zones", "private_subnet_ids",
                "public_subnet_ids", "nat_gateway_id", "nat_public_ip",
                "peering_connection_id", "shared_services_vpc_id", "shared_services_vpc_cidr")


class Problem(Exception):
    """One or more things wrong with the input: reported, never a traceback."""

    def __init__(self, messages):
        self.messages = [messages] if isinstance(messages, str) else list(messages)
        super().__init__("; ".join(self.messages))


# ------------------------------------------------------------- JSON Schema
# The keywords the two schemas in this repo use, and no others: an unknown
# keyword stops the run rather than being skipped, so a rule added to a
# schema is never silently unenforced.

_ANNOTATIONS = {"$schema", "$id", "title", "description", "default", "$defs"}
_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
}


def schema_errors(value, schema, root=None, where=""):
    """The ways value breaks schema, as a list of messages (empty: valid)."""
    root = schema if root is None else root
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/$defs/"):
            raise ValueError(f"unsupported $ref {ref!r}")
        return schema_errors(value, root["$defs"][ref[len("#/$defs/"):]], root, where)
    unknown = set(schema) - _ANNOTATIONS - {"type", "additionalProperties", "required", "properties", "pattern",
                                            "minItems", "uniqueItems", "items", "minimum", "maximum"}
    if unknown:
        raise ValueError(f"unsupported schema keywords {sorted(unknown)} at {where or 'the top'}")
    name = where or "the file"
    errors = []
    t = schema.get("type")
    if t and not _TYPES[t](value):
        return [f"{name} must be {'an' if t[0] in 'aeiou' else 'a'} {t}"]
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for k in schema.get("required", []):
            if k not in value:
                errors.append(f"{where + '.' if where else ''}{k} is required")
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(props))
            if extra:
                errors.append(f"{name}: unknown keys {extra}")
        for k, sub in props.items():
            if k in value:
                errors += schema_errors(value[k], sub, root, f"{where}.{k}" if where else k)
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{name} needs at least {schema['minItems']} item(s)")
        if schema.get("uniqueItems") and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            errors.append(f"{name} has duplicates")
        if "items" in schema:
            for i, v in enumerate(value):
                errors += schema_errors(v, schema["items"], root, f"{where}[{i}]")
    if isinstance(value, str) and "pattern" in schema and not re.search(schema["pattern"], value):
        errors.append(f"{name} is not valid: {value!r}")
    if _TYPES["number"](value):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{name} must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{name} must be at most {schema['maximum']}")
    return errors


# ------------------------------------------------------------ the file

def paths(root):
    root = Path(root)
    return {
        "environments": root / "environments",
        "schema": root / "environments" / "environment.schema.json",
        "clusters": root / "clusters",
        "cluster_schema": root / "clusters" / "cluster.schema.json",
        "clusters_json": root / "clusters.json",
        "hosted_zones": root / "hosted-zones.json",
        "prefix_groups": root / "prefix-groups.json",
        "topology": root / "topology.json",
    }


def roles_create(spec):
    """dns.roles.create, defaulting to on when there is a zone for them."""
    dns = spec.get("dns") or {}
    roles = dns.get("roles")
    if isinstance(roles, dict) and isinstance(roles.get("create"), bool):
        return roles["create"]
    return any(zone_known(dns.get(z)) for z in ("public_zone", "private_zone"))


def peering_create(spec):
    """network.peering.create: off when the key is left out."""
    return bool(((spec.get("network") or {}).get("peering") or {}).get("create"))


def zone_known(zone):
    return isinstance(zone, dict) and bool(zone.get("create") or zone.get("zone_id"))


def validate_environment(spec, stem, schema, topology=None):
    """Every problem with an environment file, as a list (empty: valid)."""
    if not isinstance(spec, dict):
        return ["The environment file must be a JSON object"]
    errors = schema_errors(spec, schema)
    if errors:
        # The rules below read the pieces the schema has just refused.
        return errors
    name = spec["name"]
    if name != stem:
        errors.append(f"name {name!r} must match the file name ({stem}.json)")

    net, nat, dns = spec["network"], spec["nat"], spec["dns"]
    if net["create"]:
        for k in ("vpc_id", "subnet_ids"):
            if k in net:
                errors.append(f"network.{k} names an existing network, but network.create is true: remove one")
        if "cidr" not in net:
            errors.append("network.cidr is required when network.create is true")
        else:
            try:
                cidr = ipaddress.ip_network(net["cidr"])
                if cidr.version != 4 or not 16 <= cidr.prefixlen <= 22:
                    errors.append(f"network.cidr must be an IPv4 range from /16 to /22 (three private and "
                                  f"three public subnets are cut from it): {net['cidr']!r}")
            except ValueError as e:
                errors.append(f"network.cidr is not a CIDR: {net['cidr']!r} ({e})")
    else:
        if "cidr" in net:
            errors.append("network.cidr is only for network.create true; for an existing network name vpc_id and subnet_ids")
        if "subnet_ids" in net and "vpc_id" not in net:
            errors.append("network.subnet_ids needs network.vpc_id, the VPC they are in")
        if nat["create"]:
            errors.append("nat.create needs the network: a NAT gateway is only made in a VPC this environment "
                          "creates (network.create true)")
        if peering_create(spec):
            errors.append("network.peering.create needs the network: only a VPC this environment creates "
                          "(network.create true) is peered with the shared services VPC. For an existing VPC "
                          "the path to shared services is yours (a transit gateway, or your own peering)")

    for z in ("public_zone", "private_zone"):
        if dns[z]["create"] and "zone_id" in dns[z]:
            errors.append(f"dns.{z}.zone_id names an existing zone, but dns.{z}.create is true: remove one")
    if dns["private_zone"]["create"] and not (net["create"] or net.get("vpc_id")):
        errors.append("dns.private_zone.create needs a VPC to associate the zone with: network.create true, "
                      "or network.vpc_id naming an existing one")

    roles = dns.get("roles") or {}
    if roles.get("create"):
        for k in ("cert_manager", "external_dns"):
            if k in roles:
                errors.append(f"dns.roles.{k} names an existing role, but dns.roles.create is true: remove one")
        if not any(zone_known(dns[z]) for z in ("public_zone", "private_zone")):
            errors.append("dns.roles.create needs a zone: the roles are scoped to the environment's zones, "
                          "and it has none (created or named by zone_id)")

    if topology is not None:
        enrolled = {}
        for accounts in (topology.get("orgConfig") or {}).values():
            if isinstance(accounts, dict):
                enrolled.update(accounts)
        if spec["account"] not in enrolled:
            errors.append(f"account {spec['account']} is not in topology.json's orgConfig: the environment "
                          f"workflows' roles are not made there, so nothing can be created in it")
        elif spec["region"] not in (enrolled[spec["account"]] or []):
            errors.append(f"region {spec['region']} is not one of account {spec['account']}'s regions in "
                          f"topology.json ({', '.join(enrolled[spec['account']] or []) or 'none'}): "
                          f"the environment workflows' roles are denied outside them")
    return errors


def load_environment(root, name, allow_example=False):
    """The validated environments/<name>.json. Raises Problem."""
    p = paths(root)
    if not re.match(r"^[a-z0-9][a-z0-9-]*$", name or ""):
        raise Problem(f"Not an environment name: {name!r} (lower-case letters, digits and hyphens)")
    stem = name
    if name.startswith("example-"):
        if not allow_example:
            raise Problem("example-*.json files are examples and are never applied: copy one to "
                          "environments/<name>.json")
        stem = name[len("example-"):]
    path = p["environments"] / f"{name}.json"
    if not path.exists():
        raise Problem(f"Environment file not found: {path} (copy environments/example-dev.json)")
    spec = common.load_json(path)
    topology = common.load_json(p["topology"]) if p["topology"].exists() else None
    errors = validate_environment(spec, stem, common.load_json(p["schema"]), topology)
    if errors:
        raise Problem(errors + [f"{path.name} is not a valid environment ({len(errors)} problem(s))"])
    return spec


def load_outputs(root, name):
    path = paths(root)["environments"] / f"{name}.outputs.json"
    return common.load_json(path) if path.exists() else {}


def zone_name(spec):
    return f"{spec['name']}.aws.{spec['domain']}"


def resolved_network(spec, outputs):
    """(vpc_id, cluster subnet ids): what was created and recorded, or what the file names."""
    net = spec["network"]
    if net["create"]:
        made = outputs.get("network") or {}
        return made.get("vpc_id") or "", list(made.get("private_subnet_ids") or [])
    return net.get("vpc_id", ""), list(net.get("subnet_ids", []))


def associate_shared(spec):
    """The private zone made here is also associated with the shared services
    VPC: when the environment's network is peered with it."""
    return spec["dns"]["private_zone"]["create"] and peering_create(spec)


def check_unit(spec, outputs, unit, action, shared_vpc_id=""):
    """What this unit needs before its Terraform runs. Raises Problem."""
    if action != "apply":
        return
    dns = spec["dns"]
    needs_shared_vpc = peering_create(spec) if unit == "network" else associate_shared(spec)
    if needs_shared_vpc and not shared_vpc_id:
        raise Problem("network.peering.create needs the shared services VPC, and repository variable "
                      "SHARED_SERVICES_VPC_ID is not set: run setup-pipeline with ENVIRONMENTS=1")
    if unit == "network":
        if not spec["network"]["create"]:
            raise Problem("network.create is false: there is no network for environment-network.yml to create. "
                          "Bring your own: name network.vpc_id and network.subnet_ids in the file.")
    elif unit == "dns":
        if not (dns["public_zone"]["create"] or dns["private_zone"]["create"] or roles_create(spec)):
            raise Problem("dns.public_zone.create, dns.private_zone.create and dns.roles.create are all off: "
                          "there is nothing for environment-dns.yml to create. Bring your own: write the "
                          "environment's entry in hosted-zones.json yourself.")
        if dns["private_zone"]["create"] and not resolved_network(spec, outputs)[0]:
            raise Problem(f"dns.private_zone.create needs the environment's VPC, and none is recorded in "
                          f"environments/{spec['name']}.outputs.json: run environment-network.yml first")


def tfvars(spec, outputs, runtime):
    """build/environment/environment.auto.tfvars.json: one file for both units."""
    net, dns = spec["network"], spec["dns"]
    return {
        "environment": {
            "name": spec["name"],
            "account_id": spec["account"],
            "region": spec["region"],
            "network": {"create": net["create"], "cidr": net.get("cidr", ""),
                        "peering": {"create": peering_create(spec)}},
            "nat": {"create": spec["nat"]["create"]},
            "dns": {
                "zone_name": zone_name(spec),
                "vpc_id": resolved_network(spec, outputs)[0],
                "public_zone": {"create": dns["public_zone"]["create"],
                                "zone_id": dns["public_zone"].get("zone_id", "")},
                "private_zone": {"create": dns["private_zone"]["create"],
                                 "zone_id": dns["private_zone"].get("zone_id", "")},
                "roles": {"create": roles_create(spec)},
                "associate_shared_services_vpc": associate_shared(spec),
            },
        },
        "runtime": runtime,
    }


# ----------------------------------------------------------------- cost tag

def normalize_cost_tag(name, value):
    """The optional cost tag, with the rules bootstrap-create-cluster.yml
    applies: "none" (the bootstrap's "not configured") and "None" (the CLI's
    text for a missing value) are empty, and a key of EKSManager is ignored,
    because it would overwrite the ownership tag IAM conditions match on."""
    if name in ("", "none", "None"):
        return "", ""
    if value in ("none", "None"):
        value = ""
    if name == "EKSManager":
        print("::warning::Resource tag key is 'EKSManager', which collides with the ownership tag IAM policy "
              "conditions match on. Ignoring the configured cost tag; set /EKSManager/config/resource-tag-name "
              "to something else.")
        return "", ""
    return name, value


def cost_tag_from_ssm():
    def get(parameter):
        r = subprocess.run(["aws", "ssm", "get-parameter", "--name", parameter,
                            "--query", "Parameter.Value", "--output", "text"], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else ""
    return normalize_cost_tag(get("/EKSManager/config/resource-tag-name"),
                              get("/EKSManager/config/resource-tag-value"))


# ----------------------------------------------------------------- prepare

def cmd_validate(a):
    spec = load_environment(a.root, a.environment, allow_example=True)
    print(f"{a.environment}.json is a valid environment: {spec['name']} in {spec['account']} / {spec['region']}, "
          f"zone {zone_name(spec)}")


def cmd_prepare(a):
    spec = load_environment(a.root, a.environment)
    outputs = load_outputs(a.root, spec["name"])
    if a.shared_services_vpc_id and not re.match(r"^vpc-[0-9a-f]{8,17}$", a.shared_services_vpc_id):
        raise Problem(f"Repository variable SHARED_SERVICES_VPC_ID is not a VPC id: {a.shared_services_vpc_id!r}")
    check_unit(spec, outputs, a.unit, a.action, a.shared_services_vpc_id)
    if not re.match(r"^[0-9]{12}$", a.shared_services_account_id or ""):
        raise Problem("The shared services account id is missing (repository variable SHARED_SERVICES_ACCOUNT_ID, "
                      "set by setup with CREATE_CLUSTER=1)")
    if not a.shared_services_region:
        raise Problem("The shared services region is missing (repository variable AWS_REGION, set by setup)")
    tag_name, tag_value = cost_tag_from_ssm() if a.cost_tag_from_ssm else ("", "")
    runtime = {
        "workload_role_name": a.workload_role_name or WORKLOAD_ROLES[a.unit],
        "shared_services_account_id": a.shared_services_account_id,
        "shared_services_region": a.shared_services_region,
        "shared_services_vpc_id": a.shared_services_vpc_id,
        "cost_tag_name": tag_name,
        "cost_tag_value": tag_value,
    }
    out = Path(a.out) / "environment.auto.tfvars.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as f:
        json.dump(tfvars(spec, outputs, runtime), f, indent=2)
        f.write("\n")
    print(f"Wrote {out}")
    create_cluster.gh_output(account_id=spec["account"], region=spec["region"],
                             state_key=f"environments/{spec['name']}/{a.unit}.tfstate")
    net, dns = spec["network"], spec["dns"]

    def zone(z):
        return "create" if dns[z]["create"] else (dns[z].get("zone_id") or "none")

    rows = [f"| Account / region | {spec['account']} / {spec['region']} |"]
    if a.unit == "network":
        rows += [f"| VPC | {net.get('cidr')} |" if net["create"] else "| VPC | not created (network.create is false) |",
                 f"| NAT gateway | {'one, for the VPC' if spec['nat']['create'] else 'none'} |",
                 f"| Peering with shared services | "
                 f"{a.shared_services_vpc_id if peering_create(spec) else 'none (network.peering.create is off)'} |"]
    else:
        rows += [f"| Zone name | {zone_name(spec)} |",
                 f"| Public zone | {zone('public_zone')} |",
                 f"| Private zone | {zone('private_zone')} |",
                 f"| Roles | {'create' if roles_create(spec) else 'not created'} |",
                 f"| Private zone in the shared services VPC | "
                 f"{a.shared_services_vpc_id if associate_shared(spec) else 'not associated'} |"]
    create_cluster.gh_summary(f"### Environment {spec['name']}: {a.unit} ({a.action})\n\n| | |\n|---|---|\n"
                              + "\n".join(rows) + "\n")


# ----------------------------------------------------------- destroy-check

def cluster_files(root):
    """clusters/<name>.json, without the examples, the records and the schema."""
    d = paths(root)["clusters"]
    if not d.is_dir():
        return []
    return [f for f in sorted(d.glob("*.json"))
            if not f.name.startswith("example-") and not f.name.endswith(".outputs.json")
            and f.name != "cluster.schema.json"]


def dependents(root, spec, outputs, unit):
    """What still uses this unit of the environment, as a list of messages."""
    p = paths(root)
    name = spec["name"]
    found = []
    if unit == "dns":
        for f in cluster_files(root):
            if (common.load_json(f) or {}).get("zone_prefix") == name:
                found.append(f"clusters/{f.name} has zone_prefix {name!r}")
        if p["clusters_json"].exists():
            for cluster, entry in sorted((common.load_json(p["clusters_json"]) or {}).items()):
                if isinstance(entry, dict) and entry.get("dns_zone_prefix") == name:
                    found.append(f"clusters.json records cluster {cluster} in zone {name!r}")
    else:
        made = outputs.get("network") or {}
        vpc_id = made.get("vpc_id")
        subnets = set(made.get("private_subnet_ids") or []) | set(made.get("public_subnet_ids") or [])
        for f in cluster_files(root):
            used = set(((common.load_json(f) or {}).get("network") or {}).get("subnet_ids") or [])
            if used & subnets:
                found.append(f"clusters/{f.name} uses this VPC's subnets ({', '.join(sorted(used & subnets))})")
        if vpc_id and p["clusters"].is_dir():
            for f in sorted(p["clusters"].glob("*.outputs.json")):
                if (common.load_json(f) or {}).get("vpc_id") == vpc_id:
                    found.append(f"clusters/{f.name} records a cluster in this VPC ({vpc_id})")
        # DNS before network: a private zone made here is associated with this VPC.
        if spec["dns"]["private_zone"]["create"] and (outputs.get("dns") or {}).get("private_zone_id"):
            found.append(f"the environment's private zone ({outputs['dns']['private_zone_id']}) is still there, "
                         f"associated with this VPC: run environment-dns.yml with action destroy first")
    return found


def blocking_records(zone, record_sets):
    """The records that make a zone not empty: everything but the zone's own
    NS and SOA."""
    apex = zone.rstrip(".") + "."
    return [f"{r.get('Name')} {r.get('Type')}" for r in record_sets
            if not (r.get("Type") in ("NS", "SOA") and r.get("Name") == apex)]


def zone_record_sets(zone_id, env):
    try:
        return create_cluster.aws(["route53", "list-resource-record-sets", "--hosted-zone-id", zone_id],
                                  env).get("ResourceRecordSets", [])
    except RuntimeError as e:
        if "NoSuchHostedZone" in str(e):
            return []      # already gone: a teardown re-run
        raise


def workload_env(account, region, role_name):
    """Credentials for the workload account: the hop the unit's Terraform
    provider takes, to the same role, with the same session name."""
    env = dict(os.environ)
    creds = create_cluster.aws(["sts", "assume-role", "--role-arn",
                                f"arn:aws:iam::{account}:role/{role_name}",
                                "--role-session-name", SESSION_NAME], env)["Credentials"]
    env.update(AWS_ACCESS_KEY_ID=creds["AccessKeyId"], AWS_SECRET_ACCESS_KEY=creds["SecretAccessKey"],
               AWS_SESSION_TOKEN=creds["SessionToken"], AWS_REGION=region, AWS_DEFAULT_REGION=region)
    return env


def cmd_destroy_check(a):
    spec = load_environment(a.root, a.environment)
    outputs = load_outputs(a.root, spec["name"])
    found = dependents(a.root, spec, outputs, a.unit)
    if a.unit == "dns" and not a.skip_records:
        made = outputs.get("dns") or {}
        zones = [(z, made.get(f"{z}_id"), made.get(f"{z}_name") or zone_name(spec))
                 for z in ("public_zone", "private_zone") if spec["dns"][z]["create"] and made.get(f"{z}_id")]
        if zones:
            env = workload_env(spec["account"], spec["region"], a.workload_role_name or WORKLOAD_ROLES[a.unit])
            for z, zone_id, name in zones:
                records = blocking_records(name, zone_record_sets(zone_id, env))
                if records:
                    shown = ", ".join(records[:10]) + (f" and {len(records) - 10} more" if len(records) > 10 else "")
                    found.append(f"the {z.split('_')[0]} zone {name} ({zone_id}) still holds {len(records)} "
                                 f"record(s) besides NS and SOA: {shown}")
    if not found:
        print(f"Nothing depends on the {a.unit} of environment {spec['name']}.")
        return
    if a.force:
        for m in found:
            print(f"::warning::force: {m}")
        create_cluster.gh_summary(f"**force** was set: the {a.unit} teardown goes on although\n\n"
                                  + "\n".join(f"- {m}" for m in found) + "\n")
        return
    raise Problem(found + [f"The {a.unit} of environment {spec['name']} is still in use ({len(found)} thing(s)): "
                           f"nothing was destroyed. Remove them first, or set the force input."])


# ------------------------------------------------------------------ record

def hosted_zone_entry(spec, dns):
    """The environment's hosted-zones.json entry, and what it still lacks.
    Only a complete entry is written: lets-encrypt.yml refuses the whole file
    over one entry without a public zone or a cert_manager role, and the
    cluster create refuses a zone without a private zone or an external_dns
    role."""
    roles = dns.get("roles") or {}
    entry = {
        "dns-zone-prefix": spec["name"],
        "private-hosted-zone": dns.get("private_zone_name") or "",
        "public-hosted-zone": dns.get("public_zone_name") or "",
        "account": spec["account"],
        "roles": {
            "cert_manager": roles.get("cert_manager") or "",
            "external_dns": roles.get("external_dns") or "",
        },
    }
    missing = [k for k in ("public-hosted-zone", "private-hosted-zone") if not entry[k]]
    missing += [f"roles.{k}" for k in ("cert_manager", "external_dns") if not entry["roles"][k]]
    return entry, missing


def update_hosted_zones(doc, entry):
    """Add or update one entry of hosted-zones.json, in its existing shape.
    Returns (doc, "added" | "updated" | "unchanged"). Raises Problem."""
    if doc is None:
        # No file yet. The two ACME settings are yours to fill in before
        # lets-encrypt.yml: staging first, as the README says.
        doc = {"acme-email": "", "acme-staging": True, "hosted-zones": []}
    zones = doc.setdefault("hosted-zones", [])
    prefix = entry["dns-zone-prefix"]
    same = [z for z in zones if z.get("dns-zone-prefix") == prefix]
    if len(same) > 1:
        raise Problem(f"hosted-zones.json has dns-zone-prefix {prefix!r} {len(same)} times: fix it by hand first")
    for z in zones:
        if z.get("dns-zone-prefix") != prefix and z.get("public-hosted-zone") == entry["public-hosted-zone"]:
            raise Problem(f"hosted-zones.json already lists the public zone {entry['public-hosted-zone']} under "
                          f"dns-zone-prefix {z.get('dns-zone-prefix')!r}: one certificate per zone")
    if not same:
        zones.append(entry)
        return doc, "added"
    old = same[0]
    if str(old.get("account")) != entry["account"]:
        raise Problem(f"hosted-zones.json's entry {prefix!r} is in account {old.get('account')}, the environment "
                      f"in {entry['account']}: they are not the same environment. Rename one.")
    before = json.dumps(old, sort_keys=True)
    old.update({k: v for k, v in entry.items() if k != "roles"})
    old.setdefault("roles", {}).update(entry["roles"])
    return doc, "unchanged" if json.dumps(old, sort_keys=True) == before else "updated"


def remove_hosted_zone(doc, spec, dns):
    """Take the environment's entry out again, when it is the one written
    from these outputs. Returns (doc, removed)."""
    entry, _ = hosted_zone_entry(spec, dns)
    zones = (doc or {}).get("hosted-zones") or []
    keep = [z for z in zones if not (
        z.get("dns-zone-prefix") == entry["dns-zone-prefix"]
        and str(z.get("account")) == entry["account"]
        and (z.get("roles") or {}).get("cert_manager", "") == entry["roles"]["cert_manager"]
        and (z.get("roles") or {}).get("external_dns", "") == entry["roles"]["external_dns"])]
    if doc is None or len(keep) == len(zones):
        return doc, False
    doc["hosted-zones"] = keep
    return doc, True


def write_json_in_order(path, data):
    """As a person wrote it: key order kept (common.write_json sorts)."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def cmd_record(a):
    spec = load_environment(a.root, a.environment)
    p = paths(a.root)
    name = spec["name"]
    outputs = load_outputs(a.root, name)
    outputs.update(name=name, account=spec["account"], region=spec["region"])
    old_dns = outputs.get("dns") or {}
    hz = common.load_json(p["hosted_zones"]) if p["hosted_zones"].exists() else None

    if a.destroyed:
        outputs.pop(a.unit, None)
        create_cluster.gh_summary(f"### Environment {name}: {a.unit} destroyed\n")
        if a.unit == "dns" and old_dns:
            hz, removed = remove_hosted_zone(hz, spec, old_dns)
            if removed:
                write_json_in_order(p["hosted_zones"], hz)
                create_cluster.gh_summary(
                    f"Removed the `{name}` entry from `hosted-zones.json`. The next `lets-encrypt.yml` run "
                    f"removes its certificate and secret.\n")
            else:
                create_cluster.gh_summary(
                    f"`hosted-zones.json` was not changed: it has no `{name}` entry written from this "
                    f"environment's outputs.\n")
    else:
        raw = common.load_json(a.terraform_outputs)

        def out(k):
            v = raw.get(k, {})
            return v.get("value") if isinstance(v, dict) else v

        if a.unit == "network":
            outputs["network"] = {k: out(k) for k in NETWORK_KEYS}
            n = outputs["network"]
            create_cluster.gh_summary(
                f"### Environment {name}: network\n\n| | |\n|---|---|\n"
                f"| VPC | {n['vpc_id']} ({n['vpc_cidr']}) |\n"
                f"| Private subnets | {', '.join(n['private_subnet_ids'] or [])} |\n"
                f"| Public subnets | {', '.join(n['public_subnet_ids'] or [])} |\n"
                f"| NAT gateway | {n['nat_gateway_id'] or 'none'}"
                f"{' (' + n['nat_public_ip'] + ': the address to allowlist)' if n['nat_public_ip'] else ''} |\n"
                f"| Peering with shared services | "
                + (f"{n['peering_connection_id']} to {n['shared_services_vpc_id']} ({n['shared_services_vpc_cidr']})"
                   if n["peering_connection_id"] else "none") + " |\n")
            if not n["peering_connection_id"]:
                create_cluster.gh_summary(
                    "No peering (`network.peering.create` is off): the path between the shared services VPC "
                    "and this one is yours to build (a transit gateway, or your own peering). A cluster "
                    "create fails at its first call to the cluster without it.\n")
        else:
            named = spec["dns"].get("roles") or {}
            dns = {
                "zone_name": zone_name(spec),
                "public_zone_id": out("public_zone_id") or "",
                "public_zone_name": out("public_zone_name") or "",
                "public_name_servers": out("public_name_servers") or [],
                "private_zone_id": out("private_zone_id") or "",
                "private_zone_name": out("private_zone_name") or "",
                "private_zone_shared_services_vpc_id": out("private_zone_shared_services_vpc_id") or "",
                # The roles made here, or (dns.roles.create false) the ones the file names.
                "roles": {
                    "cert_manager": out("cert_manager_role_arn") or named.get("cert_manager", ""),
                    "external_dns": out("external_dns_role_arn") or named.get("external_dns", ""),
                },
            }
            outputs["dns"] = dns
            create_cluster.gh_summary(
                f"### Environment {name}: DNS\n\n| | |\n|---|---|\n"
                f"| Public zone | {dns['public_zone_name'] or 'none'} {dns['public_zone_id']} |\n"
                f"| Private zone | {dns['private_zone_name'] or 'none'} {dns['private_zone_id']} |\n"
                f"| Private zone in the shared services VPC | "
                f"{dns['private_zone_shared_services_vpc_id'] or 'not associated'} |\n"
                f"| roles.cert_manager | {dns['roles']['cert_manager'] or 'none'} |\n"
                f"| roles.external_dns | {dns['roles']['external_dns'] or 'none'} |\n")
            if dns["public_name_servers"]:
                create_cluster.gh_summary(
                    f"#### Action required: delegate {dns['public_zone_name']}\n\n"
                    f"Nothing here can do this. Add these name servers as the **NS** records for "
                    f"`{dns['public_zone_name']}` at your registrar, or in the parent zone "
                    f"(`{dns['public_zone_name'].split('.', 1)[1]}`). Until then the zone does not resolve "
                    f"from the internet, and Let's Encrypt cannot validate a certificate for it.\n\n"
                    + "\n".join(f"- `{ns}`" for ns in dns["public_name_servers"]) + "\n")
            entry, missing = hosted_zone_entry(spec, dns)
            if missing:
                create_cluster.gh_summary(
                    f"`hosted-zones.json` was **not** changed: the environment has no "
                    f"{', '.join(missing)}, and an entry without them would stop `lets-encrypt.yml` or the "
                    f"cluster create. Add the `{name}` entry yourself once they exist.\n")
            else:
                hz, how = update_hosted_zones(hz, entry)
                if how != "unchanged":
                    write_json_in_order(p["hosted_zones"], hz)
                create_cluster.gh_summary(f"`hosted-zones.json`: entry `{name}` {how}.\n")
                if not hz.get("acme-email"):
                    create_cluster.gh_summary(
                        "`hosted-zones.json` has no `acme-email` yet: set it (and read the README on "
                        "`acme-staging`) before running `lets-encrypt.yml`.\n")

    path = p["environments"] / f"{name}.outputs.json"
    common.write_json(path, outputs)
    print(f"Wrote {path}")
    create_cluster.gh_output(hosted_zones="true" if p["hosted_zones"].exists() else "false")


# ------------------------------------------------------------ cluster-file

def parse_pool(text, what):
    parts = [x.strip() for x in (text or "").split(",")]
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        raise Problem(f"{what} must be <instance type>,<count>,<disk size in GiB>, like m6i.large,1,100: {text!r}")
    return {"instance_type": parts[0], "count": int(parts[1]), "disk_size": int(parts[2])}


def cluster_spec(spec, outputs, cluster, kubernetes_version, prefix_list_group, system_pool, general_pool,
                 service_cidr=SERVICE_CIDR):
    """clusters/<cluster>.json for a cluster in this environment. Raises Problem."""
    vpc_id, subnet_ids = resolved_network(spec, outputs)
    if len(subnet_ids) < 2:
        if spec["network"]["create"]:
            raise Problem(f"No subnets are recorded in environments/{spec['name']}.outputs.json: run "
                          f"environment-network.yml first")
        raise Problem("network.create is false and the environment file names no network.subnet_ids "
                      "(at least two, one per availability zone): add them")
    cidr = spec["network"].get("cidr") or (outputs.get("network") or {}).get("vpc_cidr")
    try:
        if cidr and ipaddress.ip_network(service_cidr).overlaps(ipaddress.ip_network(cidr)):
            raise Problem(f"The service CIDR {service_cidr} overlaps the environment's VPC ({cidr})")
    except ValueError as e:
        raise Problem(f"Not a CIDR: {e}")
    return {
        "name": cluster,
        "zone_prefix": spec["name"],
        "region": spec["region"],
        "kubernetes_version": kubernetes_version,
        "prefix_list_group": prefix_list_group,
        "network": {"subnet_ids": subnet_ids, "service_cidr": service_cidr},
        "node_pools": {"system": parse_pool(system_pool, "system_pool"),
                       "general": parse_pool(general_pool, "general_pool")},
    }


def validate_cluster_spec(root, cluster, cspec, spec):
    """The cluster file must pass everything the create will check: the
    schema, create_cluster.py's own validation, its zone and its prefix-list
    group. Raises Problem."""
    p = paths(root)
    errors = schema_errors(cspec, common.load_json(p["cluster_schema"]))
    if errors:
        raise Problem(errors + [f"{cluster}.json would not match clusters/cluster.schema.json"])
    try:
        create_cluster.validate_spec(cspec, cluster)
    except SystemExit:
        raise Problem(f"{cluster}.json would not pass scripts/create_cluster.py's validation (see above)")

    # The zone decides the account the cluster is created in: it must be the
    # environment's, or the cluster would land beside its VPC, not in it.
    if not p["hosted_zones"].exists():
        raise Problem(f"hosted-zones.json not found: the cluster create resolves zone_prefix {spec['name']!r} in "
                      f"it. Run environment-dns.yml first, or write the entry yourself.")
    try:
        account, _, _ = create_cluster.resolve_zone(common.load_json(p["hosted_zones"]), spec["name"])
    except SystemExit:
        raise Problem(f"hosted-zones.json has no usable entry for {spec['name']!r} (see above): run "
                      f"environment-dns.yml first, or write the entry yourself")
    if account != spec["account"]:
        raise Problem(f"hosted-zones.json puts zone {spec['name']!r} in account {account}, but the environment "
                      f"is in {spec['account']}: the cluster would be created outside its VPC's account")

    group = cspec["prefix_list_group"]
    if group.lower() != create_cluster.ALLOW_ALL:
        groups = common.load_json(p["prefix_groups"]) if p["prefix_groups"].exists() else []
        envs = {g.get("environment") for g in groups if isinstance(g, dict)} if isinstance(groups, list) else set()
        if group not in envs:
            raise Problem(f"prefix_list_group {group!r} is not an environment in prefix-groups.json "
                          f"(or use {create_cluster.ALLOW_ALL!r})")


def cmd_cluster_file(a):
    spec = load_environment(a.root, a.environment)
    outputs = load_outputs(a.root, spec["name"])
    if a.cluster.startswith("example-"):
        raise Problem("example-*.json files are examples and are never created: choose another cluster name")
    cspec = cluster_spec(spec, outputs, a.cluster, a.kubernetes_version, a.prefix_list_group,
                         a.system_pool, a.general_pool, a.service_cidr)
    validate_cluster_spec(a.root, a.cluster, cspec, spec)
    path = paths(a.root)["clusters"] / f"{a.cluster}.json"
    text = json.dumps(cspec, indent=2) + "\n"
    if path.exists() and not a.overwrite:
        raise Problem(f"clusters/{a.cluster}.json already exists, and is yours to edit: nothing was written. "
                      f"Set the overwrite input to replace it.")
    create_cluster.gh_summary(f"### clusters/{a.cluster}.json (environment {spec['name']})\n\n```json\n{text}```\n")
    if a.dry_run:
        print("Dry run: nothing written.")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        f.write(text)
    print(f"Wrote {path}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def command(name, fn):
        s = sub.add_parser(name)
        s.add_argument("--environment", required=True, help="environments/<environment>.json")
        s.add_argument("--root", default=".", help="the repository checkout")
        s.set_defaults(fn=fn)
        return s

    command("validate", cmd_validate)

    s = command("prepare", cmd_prepare)
    s.add_argument("--unit", required=True, choices=UNITS)
    s.add_argument("--action", required=True, choices=("apply", "destroy"))
    s.add_argument("--shared-services-account-id", required=True)
    s.add_argument("--shared-services-region", required=True)
    s.add_argument("--shared-services-vpc-id", default="",
                   help="the shared services VPC: the other end of network.peering.create")
    s.add_argument("--workload-role-name", default="", help="default: the unit's own role")
    s.add_argument("--cost-tag-from-ssm", action="store_true",
                   help="read the optional cost tag from /EKSManager/config, as the cluster create does")
    s.add_argument("--out", default="build/environment")

    s = command("destroy-check", cmd_destroy_check)
    s.add_argument("--unit", required=True, choices=UNITS)
    s.add_argument("--workload-role-name", default="", help="default: the unit's own role")
    s.add_argument("--force", action="store_true", help="report what depends on it, and go on")
    s.add_argument("--skip-records", action="store_true", help="do not read the zones' records (no AWS call)")

    s = command("record", cmd_record)
    s.add_argument("--unit", required=True, choices=UNITS)
    s.add_argument("--terraform-outputs", default="", help="terraform output -json, after an apply")
    s.add_argument("--destroyed", action="store_true", help="after a destroy: take the unit out of the record")

    s = command("cluster-file", cmd_cluster_file)
    s.add_argument("--cluster", required=True)
    s.add_argument("--kubernetes-version", required=True)
    s.add_argument("--prefix-list-group", required=True)
    s.add_argument("--system-pool", required=True, help="<instance type>,<count>,<disk GiB>")
    s.add_argument("--general-pool", required=True, help="<instance type>,<count>,<disk GiB>")
    s.add_argument("--service-cidr", default=SERVICE_CIDR)
    s.add_argument("--overwrite", action="store_true")
    s.add_argument("--dry-run", action="store_true")

    a = p.parse_args(argv)
    if a.cmd == "record" and not a.destroyed and not a.terraform_outputs:
        p.error("record needs --terraform-outputs, or --destroyed")
    try:
        a.fn(a)
    except Problem as e:
        for m in e.messages:
            print(f"::error::{m}")
        sys.exit(1)


if __name__ == "__main__":
    main()
