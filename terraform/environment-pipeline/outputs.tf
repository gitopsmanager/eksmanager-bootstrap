# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
output "network_role_arn" {
  description = "Set as the repository variable ENVIRONMENT_NETWORK_ROLE_ARN: the role environment-network.yml signs in to."
  value       = aws_iam_role.unit["network"].arn
}

output "dns_role_arn" {
  description = "Set as the repository variable ENVIRONMENT_DNS_ROLE_ARN: the role environment-dns.yml signs in to."
  value       = aws_iam_role.unit["dns"].arn
}

output "github_environments" {
  description = "The GitHub environments the two roles trust, which setup creates in the repository."
  value       = [for u in local.units : u.environment]
}
