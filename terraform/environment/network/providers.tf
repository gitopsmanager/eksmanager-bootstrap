# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
# The environment's workload account, through the network workflow's own role
# there (EKSManagerEnvironmentNetworkRole, made by the StackSet with
# enable_environments). The credentials this starts from are the workflow's:
# EKSManagerEnvironmentNetworkGithubActionsRole in the shared services
# account, signed in with GitHub OIDC, the only role the workload role trusts.
provider "aws" {
  region = var.environment.region

  assume_role {
    role_arn     = "arn:aws:iam::${var.environment.account_id}:role/${var.runtime.workload_role_name}"
    session_name = "eksmanager-environment"
  }
}

# The shared services account, as the workflow's own role, with no hop: the
# other end of network.peering.create (accept the peering, and the route back
# in the shared services VPC's route tables). Unused when peering is off.
provider "aws" {
  alias  = "shared_services"
  region = var.runtime.shared_services_region
}

locals {
  # The managed tags, as terraform/create-cluster sets them. EKSManager=Managed
  # is the key the workload role's policy matches on (it may create only what
  # carries it, and change or delete only what carries it): never change it.
  cost_tag = var.runtime.cost_tag_name == "" ? {} : { (var.runtime.cost_tag_name) = var.runtime.cost_tag_value }
  tags = merge(
    {
      "EKSManager"  = "Managed"
      "Deployed By" = "GitOpsManager"
      "Managed By"  = "Terraform"
      "Environment" = var.environment.name
    },
    local.cost_tag,
  )
}
