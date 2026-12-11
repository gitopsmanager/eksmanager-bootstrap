# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
"""Tests for scripts/environment.py, against the example files of this repo.

    python3 -m unittest discover -s scripts -p 'test_environment.py'
    python3 scripts/test_environment.py

Standard library only. Nothing here reaches AWS or GitHub: the one command
that does (destroy-check reading a zone's records) is tested through the
function that judges the records, with records given by hand.
"""
import contextlib
import copy
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
import create_cluster    # noqa: E402
import environment as E  # noqa: E402

NETWORK_OUTPUTS = {
    "vpc_id": {"value": "vpc-0aaa1111bbbb2222c"},
    "vpc_cidr": {"value": "10.20.0.0/16"},
    "availability_zones": {"value": ["eu-west-1a", "eu-west-1b", "eu-west-1c"]},
    "private_subnet_ids": {"value": ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f", "subnet-0fff5555aaaa6666b"]},
    "public_subnet_ids": {"value": ["subnet-0111aaaa2222bbbb3", "subnet-0444cccc5555dddd6", "subnet-0777eeee8888ffff9"]},
    "nat_gateway_id": {"value": "nat-0123456789abcdef0"},
    "nat_public_ip": {"value": "203.0.113.10"},
    "peering_connection_id": {"value": "pcx-0123456789abcdef0"},
    "shared_services_vpc_id": {"value": "vpc-0fff5555aaaa6666b"},
    "shared_services_vpc_cidr": {"value": "10.0.0.0/16"},
}
DNS_OUTPUTS = {
    "public_zone_id": {"value": "Z0PUBLICEXAMPLE"},
    "public_zone_name": {"value": "dev.aws.acme.com"},
    "public_name_servers": {"value": ["ns-1.awsdns-01.org", "ns-2.awsdns-02.co.uk", "ns-3.awsdns-03.com", "ns-4.awsdns-04.net"]},
    "private_zone_id": {"value": "Z0PRIVATEEXAMPLE"},
    "private_zone_name": {"value": "dev.aws.acme.com"},
    "private_zone_shared_services_vpc_id": {"value": "vpc-0fff5555aaaa6666b"},
    "cert_manager_role_arn": {"value": "arn:aws:iam::123456789012:role/EKSManager-env-dev-cert-manager"},
    "external_dns_role_arn": {"value": "arn:aws:iam::123456789012:role/EKSManager-env-dev-external-dns"},
}


def example():
    return json.loads((REPO / "environments" / "example-dev.json").read_text(encoding="utf-8"))


def schema():
    return json.loads((REPO / "environments" / "environment.schema.json").read_text(encoding="utf-8"))


class Repo(unittest.TestCase):
    """A throwaway copy of the files the commands read, with the example
    environment in place as environments/dev.json."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="environment-test-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / "environments").mkdir()
        (self.root / "clusters").mkdir()
        shutil.copy(REPO / "environments" / "environment.schema.json", self.root / "environments")
        shutil.copy(REPO / "environments" / "example-dev.json", self.root / "environments" / "example-dev.json")
        shutil.copy(REPO / "clusters" / "cluster.schema.json", self.root / "clusters")
        shutil.copy(REPO / "clusters" / "example-use-dev-eks2.json", self.root / "clusters")
        self.write_env(example())
        # The run summary and step outputs go nowhere.
        for k in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
            self.addCleanup(os.environ.__setitem__, k, os.environ[k]) if k in os.environ else None
            os.environ.pop(k, None)

    def write_env(self, spec, name="dev"):
        self.write(f"environments/{name}.json", spec)

    def write(self, rel, data):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return path

    def read(self, rel):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def run_cli(self, *argv):
        """Run a command; returns (exit code, what it printed)."""
        out = io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                E.main([argv[0], "--root", str(self.root), *argv[1:]])
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
                if not isinstance(e.code, int) and e.code:
                    print(e.code)
        return code, out.getvalue()

    def record(self, unit, outputs):
        f = self.write(f"build/{unit}.outputs.json", outputs)
        code, text = self.run_cli("record", "--environment", "dev", "--unit", unit, "--terraform-outputs", str(f))
        self.assertEqual(code, 0, text)
        return text


class SchemaTests(unittest.TestCase):
    def test_the_example_environment_is_valid(self):
        self.assertEqual(E.validate_environment(example(), "dev", schema()), [])

    def test_the_example_cluster_matches_the_cluster_schema(self):
        cluster_schema = json.loads((REPO / "clusters" / "cluster.schema.json").read_text(encoding="utf-8"))
        cluster = json.loads((REPO / "clusters" / "example-use-dev-eks2.json").read_text(encoding="utf-8"))
        self.assertEqual(E.schema_errors(cluster, cluster_schema), [])
        cluster["node_pools"]["system"]["count"] = 0
        cluster["network"]["subnet_ids"] = ["subnet-0aaa1111bbbb2222c"]
        cluster["extra"] = 1
        errors = " | ".join(E.schema_errors(cluster, cluster_schema))
        self.assertIn("node_pools.system.count must be at least 1", errors)
        self.assertIn("network.subnet_ids needs at least 2", errors)
        self.assertIn("unknown keys ['extra']", errors)

    def test_an_unsupported_schema_keyword_stops_the_run(self):
        with self.assertRaises(ValueError):
            E.schema_errors({}, {"type": "object", "oneOf": []})

    def test_schema_problems(self):
        for change, expected in (
            (lambda s: s.pop("domain"), "domain is required"),
            (lambda s: s.update(account="12345"), "account is not valid"),
            (lambda s: s.update(region="Dublin"), "region is not valid"),
            (lambda s: s.update(name="Dev"), "name is not valid"),
            (lambda s: s.update(name="x" * 37), "name is not valid"),
            (lambda s: s["nat"].update(create="yes"), "nat.create must be a boolean"),
            (lambda s: s["dns"].pop("private_zone"), "dns.private_zone is required"),
            (lambda s: s["dns"]["public_zone"].update(zone="x"), "unknown keys ['zone']"),
            (lambda s: s.update(resolver={"create": True}), "unknown keys ['resolver']"),
        ):
            spec = example()
            change(spec)
            errors = " | ".join(E.validate_environment(spec, "dev", schema()))
            self.assertIn(expected, errors)

    def test_the_name_must_match_the_file(self):
        self.assertIn("must match the file name", " ".join(E.validate_environment(example(), "uat", schema())))


class DependencyTests(unittest.TestCase):
    def problems(self, change, topology=None):
        spec = example()
        change(spec)
        return " | ".join(E.validate_environment(spec, "dev", schema(), topology))

    def test_nat_needs_the_network(self):
        def change(s):
            s["network"] = {"create": False, "vpc_id": "vpc-0aaa1111bbbb2222c",
                            "subnet_ids": ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"]}
        self.assertIn("nat.create needs the network", self.problems(change))

    def test_peering_needs_the_network(self):
        def change(s):
            s["network"] = {"create": False, "vpc_id": "vpc-0aaa1111bbbb2222c", "peering": {"create": True}}
            s["nat"] = {"create": False}
        self.assertIn("network.peering.create needs the network", self.problems(change))

    def test_a_private_zone_needs_a_vpc(self):
        def change(s):
            s["network"] = {"create": False}
            s["nat"] = {"create": False}
        self.assertIn("dns.private_zone.create needs a VPC", self.problems(change))

        def named(s):
            s["network"] = {"create": False, "vpc_id": "vpc-0aaa1111bbbb2222c"}
            s["nat"] = {"create": False}
        self.assertEqual(self.problems(named), "")

    def test_cidr_rules(self):
        self.assertIn("network.cidr is required", self.problems(lambda s: s["network"].pop("cidr")))
        self.assertIn("from /16 to /22", self.problems(lambda s: s["network"].update(cidr="10.20.0.0/24")))
        self.assertIn("from /16 to /22", self.problems(lambda s: s["network"].update(cidr="10.0.0.0/8")))
        self.assertIn("not a CIDR", self.problems(lambda s: s["network"].update(cidr="10.20.1.0/16")))
        self.assertEqual(self.problems(lambda s: s["network"].update(cidr="10.0.0.0/22")), "")

    def test_create_and_existing_contradict(self):
        self.assertIn("network.vpc_id names an existing network",
                      self.problems(lambda s: s["network"].update(vpc_id="vpc-0aaa1111bbbb2222c")))
        self.assertIn("dns.public_zone.zone_id names an existing zone",
                      self.problems(lambda s: s["dns"]["public_zone"].update(zone_id="Z0PUBLICEXAMPLE")))
        self.assertIn("dns.roles.cert_manager names an existing role",
                      self.problems(lambda s: s["dns"]["roles"].update(
                          cert_manager="arn:aws:iam::123456789012:role/acme-dev-cert-manager")))

    def test_subnets_need_their_vpc(self):
        def change(s):
            s["network"] = {"create": False, "subnet_ids": ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"]}
            s["nat"] = {"create": False}
            s["dns"]["private_zone"] = {"create": False}
        self.assertIn("network.subnet_ids needs network.vpc_id", self.problems(change))

    def test_roles_need_a_zone(self):
        def change(s):
            s["dns"] = {"public_zone": {"create": False}, "private_zone": {"create": False},
                        "roles": {"create": True}}
        self.assertIn("dns.roles.create needs a zone", self.problems(change))

    def test_roles_default_to_on_with_a_zone(self):
        spec = example()
        del spec["dns"]["roles"]
        self.assertTrue(E.roles_create(spec))
        spec["dns"]["public_zone"] = {"create": False}
        spec["dns"]["private_zone"] = {"create": False}
        self.assertFalse(E.roles_create(spec))
        spec["dns"]["public_zone"] = {"create": False, "zone_id": "Z0PUBLICEXAMPLE"}
        self.assertTrue(E.roles_create(spec))

    def test_the_account_and_region_must_be_enrolled(self):
        topology = json.loads((REPO / "example-topology.json").read_text(encoding="utf-8"))
        self.assertIn("is not in topology.json", self.problems(lambda s: None, topology))
        topology["orgConfig"]["ou-xxxx-workloads"]["123456789012"] = ["eu-central-1"]
        self.assertIn("is not one of account 123456789012's regions", self.problems(lambda s: None, topology))
        topology["orgConfig"]["ou-xxxx-workloads"]["123456789012"] = ["eu-west-1"]
        self.assertEqual(self.problems(lambda s: None, topology), "")


class PrepareTests(Repo):
    def prepare(self, unit, action="apply", shared_vpc="vpc-0fff5555aaaa6666b"):
        return self.run_cli("prepare", "--environment", "dev", "--unit", unit, "--action", action,
                            "--shared-services-account-id", "210987654321",
                            "--shared-services-region", "eu-central-1", "--shared-services-vpc-id", shared_vpc,
                            "--out", str(self.root / "build"))

    def test_examples_are_never_applied(self):
        code, text = self.run_cli("prepare", "--environment", "example-dev", "--unit", "network", "--action",
                                  "apply", "--shared-services-account-id", "210987654321",
                                  "--shared-services-region", "eu-central-1")
        self.assertEqual(code, 1)
        self.assertIn("examples and are never applied", text)
        code, text = self.run_cli("validate", "--environment", "example-dev")
        self.assertEqual(code, 0, text)

    def test_a_missing_file_is_named(self):
        code, text = self.run_cli("validate", "--environment", "uat")
        self.assertEqual(code, 1)
        self.assertIn("Environment file not found", text)

    def test_network_tfvars(self):
        code, text = self.prepare("network")
        self.assertEqual(code, 0, text)
        v = self.read("build/environment.auto.tfvars.json")
        self.assertEqual(v["environment"]["network"], {"create": True, "cidr": "10.20.0.0/16",
                                                       "peering": {"create": True}})
        self.assertEqual(v["environment"]["nat"], {"create": True})
        self.assertEqual(v["environment"]["account_id"], "123456789012")
        self.assertEqual(v["environment"]["region"], "eu-west-1")
        # The network workflow's own role, not the DNS one and not the agent's.
        self.assertEqual(v["runtime"], {"workload_role_name": "EKSManagerEnvironmentNetworkRole",
                                        "shared_services_account_id": "210987654321",
                                        "shared_services_region": "eu-central-1",
                                        "shared_services_vpc_id": "vpc-0fff5555aaaa6666b",
                                        "cost_tag_name": "", "cost_tag_value": ""})

    def test_each_unit_hops_to_its_own_role(self):
        self.record("network", NETWORK_OUTPUTS)
        self.assertEqual(self.prepare("dns")[0], 0)
        self.assertEqual(self.read("build/environment.auto.tfvars.json")["runtime"]["workload_role_name"],
                         "EKSManagerEnvironmentDnsRole")

    def test_peering_needs_the_shared_services_vpc(self):
        code, text = self.prepare("network", shared_vpc="")
        self.assertEqual(code, 1)
        self.assertIn("SHARED_SERVICES_VPC_ID is not set", text)
        code, text = self.prepare("network", shared_vpc="not-a-vpc")
        self.assertEqual(code, 1)
        self.assertIn("is not a VPC id", text)
        # A teardown is not held up by it.
        self.assertEqual(self.prepare("network", "destroy", shared_vpc="")[0], 0)
        # The private zone's association needs it too.
        self.record("network", NETWORK_OUTPUTS)
        code, text = self.prepare("dns", shared_vpc="")
        self.assertEqual(code, 1)
        self.assertIn("SHARED_SERVICES_VPC_ID is not set", text)

    def test_peering_off_needs_nothing_from_shared_services(self):
        for peering in ({"create": False}, None):
            spec = example()
            spec["network"].pop("peering")
            if peering:
                spec["network"]["peering"] = peering
            self.write_env(spec)
            code, text = self.prepare("network", shared_vpc="")
            self.assertEqual(code, 0, text)
            v = self.read("build/environment.auto.tfvars.json")["environment"]
            self.assertEqual(v["network"]["peering"], {"create": False})
            self.assertFalse(v["dns"]["associate_shared_services_vpc"])

    def test_network_off_is_refused_for_apply_only(self):
        spec = example()
        spec["network"] = {"create": False, "vpc_id": "vpc-0aaa1111bbbb2222c",
                           "subnet_ids": ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"]}
        spec["nat"] = {"create": False}
        self.write_env(spec)
        code, text = self.prepare("network")
        self.assertEqual(code, 1)
        self.assertIn("network.create is false", text)
        self.assertEqual(self.prepare("network", "destroy")[0], 0)
        # DNS takes the named VPC.
        code, text = self.prepare("dns")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.read("build/environment.auto.tfvars.json")["environment"]["dns"]["vpc_id"],
                         "vpc-0aaa1111bbbb2222c")

    def test_dns_needs_the_recorded_network(self):
        code, text = self.prepare("dns")
        self.assertEqual(code, 1)
        self.assertIn("run environment-network.yml first", text)
        self.record("network", NETWORK_OUTPUTS)
        code, text = self.prepare("dns")
        self.assertEqual(code, 0, text)
        dns = self.read("build/environment.auto.tfvars.json")["environment"]["dns"]
        self.assertEqual(dns, {"zone_name": "dev.aws.acme.com", "vpc_id": "vpc-0aaa1111bbbb2222c",
                               "public_zone": {"create": True, "zone_id": ""},
                               "private_zone": {"create": True, "zone_id": ""},
                               "roles": {"create": True},
                               # Peered (the example), so the private zone also answers in
                               # the shared services VPC.
                               "associate_shared_services_vpc": True})

    def test_dns_all_off_is_refused(self):
        spec = example()
        spec["dns"] = {"public_zone": {"create": False}, "private_zone": {"create": False}}
        self.write_env(spec)
        code, text = self.prepare("dns")
        self.assertEqual(code, 1)
        self.assertIn("nothing for environment-dns.yml to create", text)

    def test_cost_tag_rules(self):
        self.assertEqual(E.normalize_cost_tag("none", "x"), ("", ""))
        self.assertEqual(E.normalize_cost_tag("None", "None"), ("", ""))
        self.assertEqual(E.normalize_cost_tag("CostCentre", "none"), ("CostCentre", ""))
        self.assertEqual(E.normalize_cost_tag("CostCentre", "platform"), ("CostCentre", "platform"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(E.normalize_cost_tag("EKSManager", "x"), ("", ""))


class RecordTests(Repo):
    def test_network_then_dns_are_recorded_side_by_side(self):
        self.record("network", NETWORK_OUTPUTS)
        text = self.record("dns", DNS_OUTPUTS)
        o = self.read("environments/dev.outputs.json")
        self.assertEqual(o["account"], "123456789012")
        self.assertEqual(o["network"]["vpc_id"], "vpc-0aaa1111bbbb2222c")
        self.assertEqual(o["network"]["nat_public_ip"], "203.0.113.10")
        self.assertEqual(o["network"]["peering_connection_id"], "pcx-0123456789abcdef0")
        self.assertEqual(o["network"]["shared_services_vpc_cidr"], "10.0.0.0/16")
        self.assertEqual(o["dns"]["private_zone_shared_services_vpc_id"], "vpc-0fff5555aaaa6666b")
        self.assertEqual(o["dns"]["public_zone_id"], "Z0PUBLICEXAMPLE")
        self.assertEqual(o["dns"]["roles"]["external_dns"],
                         "arn:aws:iam::123456789012:role/EKSManager-env-dev-external-dns")
        # The name servers, and that only a person can delegate the zone.
        self.assertIn("ns-1.awsdns-01.org", text)
        self.assertIn("at your registrar, or in the parent zone (`aws.acme.com`)", text)

    def test_hosted_zones_is_created_in_the_existing_shape(self):
        self.record("dns", DNS_OUTPUTS)
        hz = self.read("hosted-zones.json")
        self.assertEqual(list(hz), ["acme-email", "acme-staging", "hosted-zones"])
        self.assertIs(hz["acme-staging"], True)
        expected = json.loads((REPO / "example-hosted-zones.json").read_text(encoding="utf-8"))["hosted-zones"][0]
        entry = hz["hosted-zones"][0]
        # The example's entry for dev, key for key; only the role names differ.
        self.assertEqual(list(entry), list(expected))
        self.assertEqual(list(entry["roles"]), list(expected["roles"]))
        for k in ("dns-zone-prefix", "private-hosted-zone", "public-hosted-zone", "account"):
            self.assertEqual(entry[k], expected[k])
        self.assertTrue(entry["roles"]["cert_manager"].endswith(":role/EKSManager-env-dev-cert-manager"))

    def test_the_cluster_create_resolves_the_entry(self):
        self.record("dns", DNS_OUTPUTS)
        account, zone, role = create_cluster.resolve_zone(self.read("hosted-zones.json"), "dev")
        self.assertEqual((account, zone), ("123456789012", "dev.aws.acme.com"))
        self.assertTrue(role.endswith("-external-dns"))

    def test_an_existing_entry_is_updated_and_the_rest_left_alone(self):
        shutil.copy(REPO / "example-hosted-zones.json", self.root / "hosted-zones.json")
        before = self.read("hosted-zones.json")
        text = self.record("dns", DNS_OUTPUTS)
        self.assertIn("entry `dev` updated", text)
        after = self.read("hosted-zones.json")
        self.assertEqual(after["acme-email"], before["acme-email"])
        self.assertEqual(after["hosted-zones"][1], before["hosted-zones"][1])
        self.assertEqual(len(after["hosted-zones"]), 2)
        self.assertEqual(after["hosted-zones"][0]["roles"]["external_dns"],
                         "arn:aws:iam::123456789012:role/EKSManager-env-dev-external-dns")
        # Again: nothing to change.
        self.assertIn("entry `dev` unchanged", self.record("dns", DNS_OUTPUTS))
        self.assertEqual(self.read("hosted-zones.json"), after)

    def test_an_entry_in_another_account_is_refused(self):
        hz = json.loads((REPO / "example-hosted-zones.json").read_text(encoding="utf-8"))
        hz["hosted-zones"][0]["account"] = "210987654321"
        self.write("hosted-zones.json", hz)
        f = self.write("build/dns.outputs.json", DNS_OUTPUTS)
        code, text = self.run_cli("record", "--environment", "dev", "--unit", "dns", "--terraform-outputs", str(f))
        self.assertEqual(code, 1)
        self.assertIn("not the same environment", text)

    def test_an_incomplete_entry_is_never_written(self):
        outputs = copy.deepcopy(DNS_OUTPUTS)
        outputs["public_zone_id"]["value"] = ""
        outputs["public_zone_name"]["value"] = ""
        outputs["public_name_servers"]["value"] = []
        outputs["cert_manager_role_arn"]["value"] = ""
        text = self.record("dns", outputs)
        self.assertIn("was **not** changed", text)
        self.assertIn("public-hosted-zone, roles.cert_manager", text)
        self.assertFalse((self.root / "hosted-zones.json").exists())

    def test_named_roles_are_used_when_roles_are_off(self):
        spec = example()
        spec["dns"]["roles"] = {"create": False,
                                "cert_manager": "arn:aws:iam::123456789012:role/acme-dev-cert-manager",
                                "external_dns": "arn:aws:iam::123456789012:role/acme-dev-external-dns"}
        self.write_env(spec)
        outputs = copy.deepcopy(DNS_OUTPUTS)
        outputs["cert_manager_role_arn"]["value"] = ""
        outputs["external_dns_role_arn"]["value"] = ""
        self.record("dns", outputs)
        expected = json.loads((REPO / "example-hosted-zones.json").read_text(encoding="utf-8"))["hosted-zones"][0]
        self.assertEqual(self.read("hosted-zones.json")["hosted-zones"][0], expected)

    def test_destroy_takes_the_unit_and_its_entry_out(self):
        shutil.copy(REPO / "example-hosted-zones.json", self.root / "hosted-zones.json")
        self.record("network", NETWORK_OUTPUTS)
        self.record("dns", DNS_OUTPUTS)
        code, text = self.run_cli("record", "--environment", "dev", "--unit", "dns", "--destroyed")
        self.assertEqual(code, 0, text)
        o = self.read("environments/dev.outputs.json")
        self.assertNotIn("dns", o)
        self.assertIn("network", o)
        hz = self.read("hosted-zones.json")
        self.assertEqual([z["dns-zone-prefix"] for z in hz["hosted-zones"]], ["we-prod"])

    def test_destroy_leaves_an_entry_it_did_not_write(self):
        self.record("dns", DNS_OUTPUTS)
        # Someone has since pointed the entry at their own roles.
        shutil.copy(REPO / "example-hosted-zones.json", self.root / "hosted-zones.json")
        before = self.read("hosted-zones.json")
        code, text = self.run_cli("record", "--environment", "dev", "--unit", "dns", "--destroyed")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.read("hosted-zones.json"), before)


class DestroyCheckTests(Repo):
    def cluster(self, name="dev-eks1", **changes):
        c = json.loads((REPO / "clusters" / "example-use-dev-eks2.json").read_text(encoding="utf-8"))
        c["name"] = name
        c.update(changes)
        self.write(f"clusters/{name}.json", c)

    def check(self, unit, *extra):
        return self.run_cli("destroy-check", "--environment", "dev", "--unit", unit, "--skip-records", *extra)

    def test_nothing_depends_on_a_new_environment(self):
        # clusters/example-use-dev-eks2.json has zone_prefix dev: examples never count.
        self.record("network", NETWORK_OUTPUTS)
        self.assertEqual(self.check("dns")[0], 0)
        self.assertEqual(self.check("network")[0], 0)

    def test_a_cluster_file_in_the_zone_blocks_dns(self):
        self.cluster()
        code, text = self.check("dns")
        self.assertEqual(code, 1)
        self.assertIn("clusters/dev-eks1.json has zone_prefix 'dev'", text)
        self.assertIn("nothing was destroyed", text)

    def test_a_registered_cluster_blocks_dns(self):
        self.write("clusters.json", {"dev-eks0": {"account": "123456789012", "region": "eu-west-1",
                                                  "environment": "dev", "dns_zone_prefix": "dev"}})
        code, text = self.check("dns")
        self.assertEqual(code, 1)
        self.assertIn("clusters.json records cluster dev-eks0", text)

    def test_a_cluster_in_the_subnets_blocks_network(self):
        self.record("network", NETWORK_OUTPUTS)
        self.cluster(zone_prefix="other")
        code, text = self.check("network")
        self.assertEqual(code, 1)
        self.assertIn("clusters/dev-eks1.json uses this VPC's subnets", text)
        # Not the DNS: the cluster is in another zone.
        self.assertEqual(self.check("dns")[0], 0)

    def test_a_recorded_cluster_in_the_vpc_blocks_network(self):
        self.record("network", NETWORK_OUTPUTS)
        self.write("clusters/old.outputs.json", {"vpc_id": "vpc-0aaa1111bbbb2222c", "subnet_ids": []})
        code, text = self.check("network")
        self.assertEqual(code, 1)
        self.assertIn("clusters/old.outputs.json records a cluster in this VPC", text)

    def test_dns_goes_before_network(self):
        self.record("network", NETWORK_OUTPUTS)
        self.record("dns", DNS_OUTPUTS)
        code, text = self.check("network")
        self.assertEqual(code, 1)
        self.assertIn("run environment-dns.yml with action destroy first", text)
        self.run_cli("record", "--environment", "dev", "--unit", "dns", "--destroyed")
        self.assertEqual(self.check("network")[0], 0)

    def test_force_reports_and_goes_on(self):
        self.cluster()
        code, text = self.check("dns", "--force")
        self.assertEqual(code, 0)
        self.assertIn("::warning::force: clusters/dev-eks1.json", text)

    def test_only_ns_and_soa_at_the_apex_leave_a_zone_empty(self):
        records = [
            {"Name": "dev.aws.acme.com.", "Type": "NS"},
            {"Name": "dev.aws.acme.com.", "Type": "SOA"},
        ]
        self.assertEqual(E.blocking_records("dev.aws.acme.com", records), [])
        records += [
            {"Name": "argocd.dev.aws.acme.com.", "Type": "A"},
            {"Name": "sub.dev.aws.acme.com.", "Type": "NS"},
            {"Name": "dev.aws.acme.com.", "Type": "TXT"},
        ]
        self.assertEqual(E.blocking_records("dev.aws.acme.com.", records),
                         ["argocd.dev.aws.acme.com. A", "sub.dev.aws.acme.com. NS", "dev.aws.acme.com. TXT"])


class ClusterFileTests(Repo):
    ARGS = ("--cluster", "dev-eks1", "--kubernetes-version", "1.36", "--prefix-list-group", "allow all",
            "--system-pool", "m6i.large,1,100", "--general-pool", "r6i.xlarge,2,150")

    def generate(self, *extra, args=None):
        return self.run_cli("cluster-file", "--environment", "dev", *(args or self.ARGS), *extra)

    def ready(self):
        self.record("network", NETWORK_OUTPUTS)
        self.record("dns", DNS_OUTPUTS)

    def test_the_file_is_what_the_create_reads(self):
        self.ready()
        code, text = self.generate()
        self.assertEqual(code, 0, text)
        c = self.read("clusters/dev-eks1.json")
        self.assertEqual(c, {
            "name": "dev-eks1",
            "zone_prefix": "dev",
            "region": "eu-west-1",
            "kubernetes_version": "1.36",
            "prefix_list_group": "allow all",
            "network": {"subnet_ids": NETWORK_OUTPUTS["private_subnet_ids"]["value"],
                        "service_cidr": "10.244.0.0/24"},
            "node_pools": {"system": {"instance_type": "m6i.large", "count": 1, "disk_size": 100},
                           "general": {"instance_type": "r6i.xlarge", "count": 2, "disk_size": 150}},
        })
        # Against the schema, and create_cluster.py's own checks.
        cluster_schema = json.loads((REPO / "clusters" / "cluster.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(E.schema_errors(c, cluster_schema), [])
        with contextlib.redirect_stdout(io.StringIO()):
            create_cluster.validate_spec(c, "dev-eks1")

    def test_create_cluster_prepare_accepts_it(self):
        """The existing create's own prepare step, run on the generated file."""
        self.ready()
        self.assertEqual(self.generate()[0], 0)
        runtime = json.dumps({"shared_services_account_id": "210987654321", "secrets_region": "eu-west-1",
                              "runner_subnet_cidr": "10.0.1.0/24", "admin_role_name": "EKSManagerAdminRole",
                              "cd_repo_url": "https://github.com/acme/cd.git"})
        argv = sys.argv
        sys.argv = ["create_cluster.py", "prepare", "--cluster", "dev-eks1",
                    "--clusters-dir", str(self.root / "clusters"),
                    "--hosted-zones", str(self.root / "hosted-zones.json"),
                    "--prefix-groups", str(self.root / "prefix-groups.json"),
                    "--runtime", runtime, "--out", str(self.root / "build" / "create-cluster")]
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                create_cluster.main()
        finally:
            sys.argv = argv
        v = self.read("build/create-cluster/create.auto.tfvars.json")["cluster"]
        self.assertEqual(v["account_id"], "123456789012")
        self.assertEqual(v["dns_zone"], "dev.aws.acme.com")
        self.assertEqual(v["external_dns_role_arn"], "arn:aws:iam::123456789012:role/EKSManager-env-dev-external-dns")
        self.assertEqual(v["subnet_ids"], NETWORK_OUTPUTS["private_subnet_ids"]["value"])

    def test_it_needs_the_network_and_the_zone(self):
        code, text = self.generate()
        self.assertEqual(code, 1)
        self.assertIn("run environment-network.yml first", text)
        self.record("network", NETWORK_OUTPUTS)
        code, text = self.generate()
        self.assertEqual(code, 1)
        self.assertIn("hosted-zones.json not found", text)

    def test_an_existing_file_is_the_users(self):
        self.ready()
        self.assertEqual(self.generate()[0], 0)
        mine = self.read("clusters/dev-eks1.json")
        mine["global_namespaces"] = ["argocd"]
        self.write("clusters/dev-eks1.json", mine)
        code, text = self.generate()
        self.assertEqual(code, 1)
        self.assertIn("already exists, and is yours to edit", text)
        self.assertEqual(self.read("clusters/dev-eks1.json"), mine)
        self.assertEqual(self.generate("--overwrite")[0], 0)
        self.assertNotIn("global_namespaces", self.read("clusters/dev-eks1.json"))

    def test_a_dry_run_writes_nothing(self):
        self.ready()
        code, text = self.generate("--dry-run")
        self.assertEqual(code, 0, text)
        self.assertIn('"zone_prefix": "dev"', text)
        self.assertFalse((self.root / "clusters" / "dev-eks1.json").exists())

    def test_bad_inputs_are_refused(self):
        self.ready()
        for change, expected in (
            ({"--kubernetes-version": "1.3"}, "kubernetes_version is not valid"),
            ({"--system-pool": "m6i.large,1"}, "system_pool must be"),
            ({"--general-pool": "r6i.xlarge,0,150"}, "node_pools.general.count must be at least 1"),
            ({"--cluster": "Dev_EKS"}, "name is not valid"),
            ({"--cluster": "example-eks"}, "examples and are never created"),
            ({"--prefix-list-group": "dev"}, "is not an environment in prefix-groups.json"),
        ):
            args = list(self.ARGS)
            for k, v in change.items():
                args[args.index(k) + 1] = v
            code, text = self.generate(args=args)
            self.assertEqual(code, 1, text)
            self.assertIn(expected, text)
        code, text = self.generate("--service-cidr", "10.20.250.0/24")
        self.assertEqual(code, 1)
        self.assertIn("overlaps the environment's VPC", text)

    def test_a_prefix_list_group_from_the_file(self):
        self.ready()
        shutil.copy(REPO / "example-prefix-groups.json", self.root / "prefix-groups.json")
        args = list(self.ARGS)
        args[args.index("--prefix-list-group") + 1] = "dev"
        code, text = self.generate(args=args)
        self.assertEqual(code, 0, text)

    def test_the_zone_must_be_in_the_environments_account(self):
        self.ready()
        hz = self.read("hosted-zones.json")
        hz["hosted-zones"][0]["account"] = "210987654321"
        self.write("hosted-zones.json", hz)
        code, text = self.generate()
        self.assertEqual(code, 1)
        self.assertIn("outside its VPC's account", text)

    def test_bring_your_own_network(self):
        spec = example()
        spec["network"] = {"create": False, "vpc_id": "vpc-0aaa1111bbbb2222c",
                           "subnet_ids": ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"]}
        spec["nat"] = {"create": False}
        self.write_env(spec)
        self.record("dns", DNS_OUTPUTS)
        code, text = self.generate()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.read("clusters/dev-eks1.json")["network"]["subnet_ids"],
                         ["subnet-0aaa1111bbbb2222c", "subnet-0ddd3333eeee4444f"])


class TfvarsMatchTerraformTests(unittest.TestCase):
    """The variables written are the ones the two units declare."""

    def test_every_declared_attribute_is_written(self):
        v = E.tfvars(example(), {}, {"workload_role_name": "EKSManagerEnvironmentNetworkRole",
                                     "shared_services_account_id": "210987654321",
                                     "shared_services_region": "eu-central-1",
                                     "shared_services_vpc_id": "vpc-0fff5555aaaa6666b",
                                     "cost_tag_name": "", "cost_tag_value": ""})

        def flat(d, prefix=""):
            for k, x in d.items():
                yield prefix + k
                if isinstance(x, dict):
                    yield from flat(x, prefix + k + ".")

        written = {k.rsplit(".", 1)[-1] for k in flat(v)}
        for unit in ("network", "dns"):
            text = (REPO / "terraform" / "environment" / unit / "variables.tf").read_text(encoding="utf-8")
            declared = set(re.findall(r"^\s+([a-z_]+)\s+= (?:string|bool|optional|object)", text, re.M)) - {"type"}
            self.assertTrue(declared, unit)
            self.assertEqual(declared - written, set(), f"{unit}: declared but never written")


class RoleWiringTests(unittest.TestCase):
    """The names that must agree across the StackSet, the sign-in roles, the
    SCP, the workflows and this script: a role per workflow, and never
    EKSManagerAdminRole."""

    def text(self, rel):
        return (REPO / rel).read_text(encoding="utf-8")

    def test_each_workflow_has_its_own_roles_and_github_environment(self):
        pipeline = self.text("terraform/environment-pipeline/main.tf")
        stackset = self.text("aws/modules/stackset/eksmanager-enable-account-stackset.yaml")
        scp = self.text("aws/modules/scp/main.tf")
        for unit, title in (("network", "Network"), ("dns", "Dns")):
            workload = E.WORKLOAD_ROLES[unit]
            sign_in = f"EKSManagerEnvironment{title}GithubActionsRole"
            self.assertEqual(workload, f"EKSManagerEnvironment{title}Role")
            workflow = self.text(f".github/workflows/environment-{unit}.yml")
            # The job declares the GitHub environment the sign-in role trusts ...
            self.assertRegex(workflow, rf"(?m)^    environment: environment-{unit}$")
            self.assertIn(f'environment   = "environment-{unit}"', pipeline)
            # ... signs in to that role, and hops to its own workload role.
            self.assertIn(f"vars.ENVIRONMENT_{unit.upper()}_ROLE_ARN", workflow)
            self.assertIn(f'role          = "{sign_in}"', pipeline)
            self.assertIn(f'workload_role = "{workload}"', pipeline)
            # The workload role exists in the StackSet and trusts only its sign-in role.
            self.assertIn(f"  {workload}:\n", stackset.replace("\r\n", "\n"))
            self.assertEqual(stackset.count(f":role/{sign_in}"), 1)
            # The SCP protects the sign-in role.
            self.assertIn(f":role/{sign_in}", scp)

    def test_the_sign_in_roles_trust_a_github_environment_only(self):
        pipeline = self.text("terraform/environment-pipeline/main.tf")
        self.assertIn(':environment:${each.value.environment}"', pipeline)
        self.assertNotIn("ref:refs/heads", pipeline.split("resource \"aws_iam_role\" \"unit\"")[1].split("#")[0])

    def test_nothing_uses_the_admin_role(self):
        for rel in (".github/workflows/environment-network.yml", ".github/workflows/environment-dns.yml",
                    ".github/workflows/environment-cluster-file.yml",
                    "terraform/environment/network/providers.tf", "terraform/environment/dns/providers.tf",
                    "terraform/environment-pipeline/main.tf", "terraform/environment-pipeline/variables.tf"):
            # Mentioned only to say it is not used.
            for line in self.text(rel).splitlines():
                if "EKSManagerAdminRole" in line:
                    self.assertTrue(line.lstrip().startswith("#"), f"{rel}: {line}")
        self.assertNotIn("EKSManagerAdminRole", self.text("scripts/environment.py").split('"""', 2)[2]
                         .replace("Not EKSManagerAdminRole.", ""))

    def test_the_cluster_file_workflow_has_no_cloud_and_no_github_environment(self):
        workflow = self.text(".github/workflows/environment-cluster-file.yml")
        self.assertNotIn("id-token", workflow)
        self.assertNotIn("configure-aws-credentials", workflow)
        self.assertNotRegex(workflow, r"(?m)^    environment:")

    def test_the_stackset_roles_are_behind_the_switch(self):
        stackset = self.text("aws/modules/stackset/eksmanager-enable-account-stackset.yaml").replace("\r\n", "\n")
        start = stackset.index("%{ if enable_environments ~}")
        end = stackset.index("%{ endif ~}", start)
        outside = stackset[:start] + stackset[end:]
        self.assertNotIn("EKSManagerEnvironment", outside)
        self.assertNotIn("enable_environments", outside)


if __name__ == "__main__":
    unittest.main()
