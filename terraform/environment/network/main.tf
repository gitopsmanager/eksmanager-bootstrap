# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
# -----------------------------------------------------------------------------
# An environment's network: one VPC, three private subnets across three
# availability zones (the clusters', and their internal load balancers'),
# three small public subnets (the NAT gateway's, and public load balancers'),
# an internet gateway, ONE NAT gateway for the whole VPC when nat.create, the
# route tables, and (network.peering.create) a peering with the shared
# services VPC, with the routes on both sides.
#
# Names (the Name tag): <name>-vpc, <name>-private-<az>, <name>-public-<az>,
# <name>-igw, <name>-nat (the gateway and its address), <name>-private-rt,
# <name>-public-rt, <name>-peer-shared-services.
#
# Everything is behind network.create: off, this unit makes nothing and the
# environment file names the existing vpc_id and subnet_ids instead
# (environment-network.yml refuses an apply then, before Terraform runs).
#
# What terraform/create-cluster expects of the subnets it is given, and gets
# here: at least two, one per availability zone, in one VPC (1-cluster reads
# the VPC from the first); private, with a route out for image pulls (the
# NAT gateway); kubernetes.io/role/internal-elb on them for the Traefik NLB.
# No launch template, here or anywhere.
#
# Addresses, for a VPC of /16 (any size from /16 to /22 divides the same way):
#   private  three quarters of the VPC, one each   10.20.0.0/18, .64.0/18, .128.0/18
#   public   three small blocks in the last quarter 10.20.192.0/22, .196.0/22, .200.0/22
# -----------------------------------------------------------------------------

locals {
  create = var.environment.network.create
  nat    = local.create && var.environment.nat.create
  name   = var.environment.name
  # Only for a VPC made here: its route table is this unit's to add a route to.
  peering = local.create && var.environment.network.peering.create

  # The first three availability zones by name: stable from one run to the
  # next (a region gains zones at the end of the alphabet).
  azs = local.create ? slice(sort(data.aws_availability_zones.available[0].names), 0, 3) : []

  private_cidrs = { for i, az in local.azs : az => cidrsubnet(var.environment.network.cidr, 2, i) }
  public_cidrs  = { for i, az in local.azs : az => cidrsubnet(var.environment.network.cidr, 6, 48 + i) }
}

data "aws_availability_zones" "available" {
  count = local.create ? 1 : 0
  state = "available"

  # Not Local Zones or Wavelength: EKS control planes do not run there.
  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }

  lifecycle {
    postcondition {
      condition     = length(self.names) >= 3
      error_message = "The region has fewer than three availability zones available to this account; the environment's network needs three."
    }
  }
}

# ------------------------------------------------------------------ the VPC

resource "aws_vpc" "this" {
  count      = local.create ? 1 : 0
  cidr_block = var.environment.network.cidr

  # Both on: EKS nodes register by their private DNS names, and a private
  # hosted zone answers only in a VPC with both (terraform/environment/dns).
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = merge(local.tags, { Name = "${local.name}-vpc" })
}

resource "aws_internet_gateway" "this" {
  count  = local.create ? 1 : 0
  vpc_id = aws_vpc.this[0].id
  tags   = merge(local.tags, { Name = "${local.name}-igw" })
}

# ------------------------------------------------------------------ subnets
# The role tags are what EKS and the AWS Load Balancer Controller look for
# when they place a load balancer: elb on public subnets, internal-elb on
# private ones. No kubernetes.io/cluster/<name> tag: without one a subnet
# serves every cluster in the VPC, which is the point of a shared environment.

resource "aws_subnet" "private" {
  for_each          = local.private_cidrs
  vpc_id            = aws_vpc.this[0].id
  availability_zone = each.key
  cidr_block        = each.value

  tags = merge(local.tags, {
    Name                              = "${local.name}-private-${each.key}"
    "kubernetes.io/role/internal-elb" = "1"
  })
}

resource "aws_subnet" "public" {
  for_each          = local.public_cidrs
  vpc_id            = aws_vpc.this[0].id
  availability_zone = each.key
  cidr_block        = each.value

  # Nothing launched here gets a public address by default: the NAT gateway
  # has its Elastic IP, and a public load balancer gets its own.
  map_public_ip_on_launch = false

  tags = merge(local.tags, {
    Name                     = "${local.name}-public-${each.key}"
    "kubernetes.io/role/elb" = "1"
  })
}

# ---------------------------------------------------------- the NAT gateway
# One for the VPC, in the first public subnet: an availability zone outage
# there takes the private subnets' way out with it. A gateway per zone is the
# resilient (and three times the price) alternative, and is not built.

resource "aws_eip" "nat" {
  count  = local.nat ? 1 : 0
  domain = "vpc"
  tags   = merge(local.tags, { Name = "${local.name}-nat" })

  depends_on = [aws_internet_gateway.this]
}

resource "aws_nat_gateway" "this" {
  count         = local.nat ? 1 : 0
  allocation_id = aws_eip.nat[0].id
  subnet_id     = aws_subnet.public[local.azs[0]].id
  tags          = merge(local.tags, { Name = "${local.name}-nat" })

  depends_on = [aws_internet_gateway.this]
}

# -------------------------------------------------------------- route tables
# One public (out through the internet gateway) and one private (out through
# the NAT gateway, when there is one: with nat.create off the private subnets
# have no default route until you add your own, e.g. a transit gateway).

resource "aws_route_table" "public" {
  count  = local.create ? 1 : 0
  vpc_id = aws_vpc.this[0].id
  tags   = merge(local.tags, { Name = "${local.name}-public-rt" })
}

resource "aws_route" "public_internet" {
  count                  = local.create ? 1 : 0
  route_table_id         = aws_route_table.public[0].id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.this[0].id
}

resource "aws_route_table_association" "public" {
  for_each       = aws_subnet.public
  subnet_id      = each.value.id
  route_table_id = aws_route_table.public[0].id
}

resource "aws_route_table" "private" {
  count  = local.create ? 1 : 0
  vpc_id = aws_vpc.this[0].id
  tags   = merge(local.tags, { Name = "${local.name}-private-rt" })
}

resource "aws_route" "private_nat" {
  count                  = local.nat ? 1 : 0
  route_table_id         = aws_route_table.private[0].id
  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = aws_nat_gateway.this[0].id
}

resource "aws_route_table_association" "private" {
  for_each       = aws_subnet.private
  subnet_id      = each.value.id
  route_table_id = aws_route_table.private[0].id
}

# ------------------------------------------- peering with shared services
# network.peering.create: the clusters' API endpoints are private, and what
# creates and manages a cluster (the runners, the agent) lives in the shared
# services VPC. This is the path between the two:
#
#   requested from the environment's account (here, the default provider),
#   accepted in the shared services account (the workflow's own role),
#   a route to the shared services VPC in this VPC's private route table,
#   a route to this VPC in every route table of the shared services VPC.
#
# The two ranges must not overlap: AWS refuses the peering if they do.
#
# Off: the path is yours to build (a transit gateway, or your own peering);
# nothing here does it.

data "aws_vpc" "shared_services" {
  count    = local.peering ? 1 : 0
  provider = aws.shared_services
  id       = var.runtime.shared_services_vpc_id
}

# Every route table of the shared services VPC, its main one included: the
# repo records the VPC (setup-pipeline's VPC_ID), not which of its subnets
# need the way to an environment.
data "aws_route_tables" "shared_services" {
  count    = local.peering ? 1 : 0
  provider = aws.shared_services
  vpc_id   = var.runtime.shared_services_vpc_id
}

resource "aws_vpc_peering_connection" "shared_services" {
  count         = local.peering ? 1 : 0
  vpc_id        = aws_vpc.this[0].id
  peer_owner_id = var.runtime.shared_services_account_id
  peer_vpc_id   = var.runtime.shared_services_vpc_id
  # Always named, the same region or another: the acceptance is then always
  # the accepter resource below, never auto_accept here.
  peer_region = var.runtime.shared_services_region
  tags        = merge(local.tags, { Name = "${local.name}-peer-shared-services" })

  lifecycle {
    precondition {
      condition     = var.runtime.shared_services_vpc_id != ""
      error_message = "network.peering.create needs the shared services VPC: repository variable SHARED_SERVICES_VPC_ID (set by setup-pipeline with ENVIRONMENTS=1)."
    }
  }
}

resource "aws_vpc_peering_connection_accepter" "shared_services" {
  count                     = local.peering ? 1 : 0
  provider                  = aws.shared_services
  vpc_peering_connection_id = aws_vpc_peering_connection.shared_services[0].id
  auto_accept               = true
  # The shared services account's own tags on the connection. No
  # EKSManager=Managed here: nothing in that account matches on it.
  tags = { Name = "${local.name}-peer-shared-services" }
}

# Through the accepter, so the route is made once the peering is active.
resource "aws_route" "private_shared_services" {
  count                     = local.peering ? 1 : 0
  route_table_id            = aws_route_table.private[0].id
  destination_cidr_block    = data.aws_vpc.shared_services[0].cidr_block
  vpc_peering_connection_id = aws_vpc_peering_connection_accepter.shared_services[0].id
}

resource "aws_route" "shared_services_environment" {
  for_each                  = local.peering ? toset(data.aws_route_tables.shared_services[0].ids) : toset([])
  provider                  = aws.shared_services
  route_table_id            = each.value
  destination_cidr_block    = aws_vpc.this[0].cidr_block
  vpc_peering_connection_id = aws_vpc_peering_connection_accepter.shared_services[0].id
}
