# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
# -----------------------------------------------------------------------------
# An environment's DNS: the public zone, the private zone (associated with the
# environment's VPC), and the two roles hosted-zones.json names for a zone:
#
#   roles.cert_manager   EKSManager-env-<name>-cert-manager: assumed by
#                        EKSManagerLetsEncryptRole (shared services) to write the
#                        DNS-01 challenge into the PUBLIC zone
#   roles.external_dns   EKSManager-env-<name>-external-dns: external-dns in the
#                        clusters, through EKS Pod Identity, writes their records
#                        into both zones
#
# Their trust and permissions are the repo's own example files, read here, so
# what is deployed is what those files say:
#   example-cert-manager-trust-statement.json   example-cert-manager-policy.json
#   example-external-dns-pod-identity-trust.json  example-external-dns-policy.json
#
# Each piece has its switch (public_zone.create, private_zone.create,
# roles.create). A zone that is off may be named by zone_id instead, and the
# roles then cover it; off with no zone_id, it is left out of them.
#
# Roles are named EKSManager-env-* and carry EKSManagerRoleBoundary: the DNS
# workflow's role may create no other kind (StackSet:
# EKSManagerEnvironmentDnsRole, CreateZoneRolesUnderTheBoundary). "env-" keeps
# them clear of the names the cluster operators manage (EKSManager-app-*,
# EKSManager-plat-*, EKSManager-*-node, EKSManager-*-control-plane).
#
# With network.peering.create the private zone is also associated with the
# shared services VPC, so what runs there (the runners, the agent) resolves
# the clusters' private names.
# -----------------------------------------------------------------------------

locals {
  dns = var.environment.dns

  public_create  = local.dns.public_zone.create
  private_create = local.dns.private_zone.create

  # Known at plan time, unlike the ids of zones not made yet.
  public_known  = local.public_create || local.dns.public_zone.zone_id != ""
  private_known = local.private_create || local.dns.private_zone.zone_id != ""

  public_zone_id  = local.public_create ? aws_route53_zone.public[0].zone_id : local.dns.public_zone.zone_id
  private_zone_id = local.private_create ? aws_route53_zone.private[0].zone_id : local.dns.private_zone.zone_id

  public_zone_name = local.public_create ? local.dns.zone_name : (
    local.public_known ? trimsuffix(data.aws_route53_zone.public_existing[0].name, ".") : ""
  )
  private_zone_name = local.private_create ? local.dns.zone_name : (
    local.private_known ? trimsuffix(data.aws_route53_zone.private_existing[0].name, ".") : ""
  )

  cert_manager_role = local.dns.roles.create && local.public_known
  external_dns_role = local.dns.roles.create && (local.public_known || local.private_known)

  # The example files, at the root of this repo.
  examples = "${path.module}/../../.."

  cert_manager_trust = jsonencode({
    Version = "2012-10-17"
    Statement = jsondecode(replace(
      file("${local.examples}/example-cert-manager-trust-statement.json"),
      "SHARED_SERVICES_ACCOUNT_ID", var.runtime.shared_services_account_id,
    )).Statement
  })

  cert_manager_policy = jsonencode({
    Version = "2012-10-17"
    Statement = jsondecode(replace(
      file("${local.examples}/example-cert-manager-policy.json"),
      "PUBLIC_ZONE_ID", local.public_zone_id,
    )).Statement
  })

  external_dns_trust = jsonencode({
    Version   = "2012-10-17"
    Statement = jsondecode(file("${local.examples}/example-external-dns-pod-identity-trust.json")).Statement
  })

  # The example names both zones. A zone this environment does not have is
  # dropped from the statement (decided on what is known at plan time), then
  # the placeholders become the zone ids.
  external_dns_example = jsondecode(file("${local.examples}/example-external-dns-policy.json"))
  external_dns_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      for s in local.external_dns_example.Statement : merge(s, {
        Resource = [
          for r in try(tolist(s.Resource), [s.Resource]) :
          replace(replace(r, "PUBLIC_ZONE_ID", local.public_zone_id), "PRIVATE_ZONE_ID", local.private_zone_id)
          if !(strcontains(r, "PUBLIC_ZONE_ID") && !local.public_known) && !(strcontains(r, "PRIVATE_ZONE_ID") && !local.private_known)
        ]
      })
    ]
  })
}

# -------------------------------------------------------------------- zones
# force_destroy is on so that a teardown can remove a zone that still holds
# records. Whether it MAY is decided before Terraform runs, not here:
# environment-dns.yml refuses a destroy while a zone holds anything but its
# NS and SOA records (scripts/environment.py destroy-check), unless its force
# input is set; and it refuses any apply that would delete a zone, unless
# force is set (scripts/plan_guard.py).

resource "aws_route53_zone" "public" {
  count         = local.public_create ? 1 : 0
  name          = local.dns.zone_name
  comment       = "EKS Manager environment ${var.environment.name}: public"
  force_destroy = true
  tags          = local.tags
}

resource "aws_route53_zone" "private" {
  count         = local.private_create ? 1 : 0
  name          = local.dns.zone_name
  comment       = "EKS Manager environment ${var.environment.name}: private"
  force_destroy = true
  tags          = local.tags

  vpc {
    vpc_id     = local.dns.vpc_id
    vpc_region = var.environment.region
  }

  # The VPCs added afterwards are not this block's to remove: the shared
  # services VPC (the association below), and any other VPC you associate.
  # Without this, the next apply would take those associations away again.
  lifecycle {
    ignore_changes = [vpc]

    precondition {
      condition     = local.dns.vpc_id != ""
      error_message = "A private zone needs a VPC: run environment-network.yml first (network.create), or name network.vpc_id in the environment file."
    }
  }
}

# Zones that already exist, named by id: read for their names (hosted-zones.json).
data "aws_route53_zone" "public_existing" {
  count   = !local.public_create && local.public_known ? 1 : 0
  zone_id = local.dns.public_zone.zone_id
}

data "aws_route53_zone" "private_existing" {
  count   = !local.private_create && local.private_known ? 1 : 0
  zone_id = local.dns.private_zone.zone_id
}

# -------------------------------------------------------------------- roles

resource "aws_iam_role" "cert_manager" {
  count                = local.cert_manager_role ? 1 : 0
  name                 = "EKSManager-env-${var.environment.name}-cert-manager"
  description          = "DNS-01 challenge records in the public zone of environment ${var.environment.name}, for the Let's Encrypt pipeline"
  permissions_boundary = local.boundary_arn
  assume_role_policy   = local.cert_manager_trust
  tags                 = merge(local.tags, { Name = "EKSManager-env-${var.environment.name}-cert-manager" })
}

resource "aws_iam_role_policy" "cert_manager" {
  count  = local.cert_manager_role ? 1 : 0
  name   = "Route53AcmeChallenge"
  role   = aws_iam_role.cert_manager[0].id
  policy = local.cert_manager_policy
}

resource "aws_iam_role" "external_dns" {
  count                = local.external_dns_role ? 1 : 0
  name                 = "EKSManager-env-${var.environment.name}-external-dns"
  description          = "external-dns records in the zones of environment ${var.environment.name}, through EKS Pod Identity"
  permissions_boundary = local.boundary_arn
  assume_role_policy   = local.external_dns_trust
  tags                 = merge(local.tags, { Name = "EKSManager-env-${var.environment.name}-external-dns" })
}

resource "aws_iam_role_policy" "external_dns" {
  count  = local.external_dns_role ? 1 : 0
  name   = "Route53Access"
  role   = aws_iam_role.external_dns[0].id
  policy = local.external_dns_policy
}

# ------------------------------- the shared services VPC and the private zone
# A VPC in another account is associated in two steps: the zone's account
# authorizes it (here, the default provider), then the VPC's account makes the
# association (the workflow's own role in shared services).
#
# The authorization is kept while the association exists, so the two are
# created and removed together.

locals {
  associate_shared = local.private_create && local.dns.associate_shared_services_vpc
  cross_account    = var.environment.account_id != var.runtime.shared_services_account_id
}

resource "aws_route53_vpc_association_authorization" "shared_services" {
  count      = local.associate_shared && local.cross_account ? 1 : 0
  zone_id    = aws_route53_zone.private[0].zone_id
  vpc_id     = var.runtime.shared_services_vpc_id
  vpc_region = var.runtime.shared_services_region
}

resource "aws_route53_zone_association" "shared_services" {
  count      = local.associate_shared ? 1 : 0
  provider   = aws.shared_services
  zone_id    = aws_route53_zone.private[0].zone_id
  vpc_id     = var.runtime.shared_services_vpc_id
  vpc_region = var.runtime.shared_services_region

  depends_on = [aws_route53_vpc_association_authorization.shared_services]

  lifecycle {
    precondition {
      condition     = var.runtime.shared_services_vpc_id != ""
      error_message = "Associating the private zone with the shared services VPC needs repository variable SHARED_SERVICES_VPC_ID (set by setup-pipeline with ENVIRONMENTS=1)."
    }
  }
}
