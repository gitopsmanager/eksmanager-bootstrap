# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
# Recorded in environments/<environment>.outputs.json and written into
# hosted-zones.json (scripts/environment.py record). Empty: not there.
output "public_zone_id" {
  value = local.public_zone_id
}

output "public_zone_name" {
  value = local.public_zone_name
}

output "public_name_servers" {
  description = "Of a public zone made here: the NS records to add at the registrar or in the parent zone. Nothing here can do that."
  value       = local.public_create ? aws_route53_zone.public[0].name_servers : []
}

output "private_zone_id" {
  value = local.private_zone_id
}

output "private_zone_name" {
  value = local.private_zone_name
}

output "cert_manager_role_arn" {
  value = local.cert_manager_role ? aws_iam_role.cert_manager[0].arn : ""
}

output "external_dns_role_arn" {
  value = local.external_dns_role ? aws_iam_role.external_dns[0].arn : ""
}

output "private_zone_shared_services_vpc_id" {
  description = "The shared services VPC the private zone is also associated with (network.peering.create). Empty: not associated."
  value       = local.associate_shared ? var.runtime.shared_services_vpc_id : ""
}
