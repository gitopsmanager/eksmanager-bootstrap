# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
variable "shared_services_account_id" {
  description = "The shared services account: where the sign-in roles and the state bucket are."
  type        = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.shared_services_account_id))
    error_message = "shared_services_account_id must be a 12-digit account id."
  }
}

variable "region" {
  description = "The shared services region."
  type        = string
}

variable "shared_services_role_name" {
  description = "Role setup assumes into the shared services account (setup-pipeline.sh's SHARED_SERVICES_ROLE_NAME)."
  type        = string
  default     = "AWSControlTowerExecution"
}

variable "state_bucket" {
  description = "The create's state bucket (terraform/create-cluster-pipeline's state_bucket output, eksmanager-clusters-<shared services account>). The environments' states go under environments/ in it."
  type        = string
}

variable "github_repo" {
  description = "GitHub org/repo of the client's private copy, e.g. your-org/eksmanager-bootstrap. Scopes the sign-in roles' trust."
  type        = string
}

variable "github_owner_id" {
  description = "Numeric GitHub owner (org/user) id, for the immutable subject claim. Empty: the legacy repo:OWNER/REPO form. Same variable, same meaning, as iam/lets-encrypt-pipeline-tf."
  type        = string
  default     = ""
}

variable "github_repo_id" {
  description = "Numeric GitHub repository id, for the immutable subject claim. Empty: the legacy form."
  type        = string
  default     = ""
}

variable "github_oidc_provider_arn" {
  description = "The shared services account's GitHub Actions OIDC provider (iam/codebuild-pipeline-tf's github_oidc_provider_arn output): an account holds only one."
  type        = string
}

variable "vpc_id" {
  description = "The shared services VPC (setup-pipeline's VPC_ID: the agent's and the runners'). With network.peering.create an environment's VPC is peered with it and its private zone associated with it; the roles' permissions for that are scoped to this VPC."
  type        = string
  validation {
    condition     = can(regex("^vpc-[0-9a-f]{8,17}$", var.vpc_id))
    error_message = "vpc_id must be a VPC id."
  }
}
