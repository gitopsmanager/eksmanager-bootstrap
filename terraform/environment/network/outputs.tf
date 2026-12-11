# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
# Recorded in environments/<environment>.outputs.json (scripts/environment.py
# record), where environment-dns.yml and environment-cluster-file.yml read them.
output "vpc_id" {
  value = one(aws_vpc.this[*].id)
}

output "vpc_cidr" {
  value = one(aws_vpc.this[*].cidr_block)
}

output "availability_zones" {
  value = local.azs
}

output "private_subnet_ids" {
  description = "The clusters' subnets: network.subnet_ids in clusters/<cluster>.json."
  value       = [for az in local.azs : aws_subnet.private[az].id]
}

output "public_subnet_ids" {
  value = [for az in local.azs : aws_subnet.public[az].id]
}

output "nat_gateway_id" {
  value = one(aws_nat_gateway.this[*].id)
}

output "nat_public_ip" {
  description = "The address everything in the private subnets leaves from: the one to allowlist."
  value       = one(aws_eip.nat[*].public_ip)
}

output "peering_connection_id" {
  description = "The peering with the shared services VPC (network.peering.create)."
  value       = one(aws_vpc_peering_connection.shared_services[*].id)
}

output "shared_services_vpc_id" {
  description = "The VPC peered with: environment-dns.yml associates the private zone with it."
  value       = local.peering ? var.runtime.shared_services_vpc_id : null
}

output "shared_services_vpc_cidr" {
  value = one(data.aws_vpc.shared_services[*].cidr_block)
}
