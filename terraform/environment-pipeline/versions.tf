# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
# Terraform (see terraform/README.md). Run by setup-pipeline.sh/.ps1 with
# ENVIRONMENTS=1, beside terraform/create-cluster-pipeline and in the same
# way: management credentials, assuming shared_services_role_name into the
# shared services account. Its state sits with theirs:
#   s3://eksmanager-tfstate-<shared services account>/setup/environment-pipeline/terraform.tfstate
terraform {
  required_version = ">= 1.11.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  backend "s3" {
    key          = "setup/environment-pipeline/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = var.region

  assume_role {
    role_arn     = "arn:aws:iam::${var.shared_services_account_id}:role/${var.shared_services_role_name}"
    session_name = "eksmanager-environment-pipeline-setup"
  }

  default_tags {
    tags = {
      "ManagedBy"   = "EKSManager"
      "Deployed By" = "GitOpsManager"
      "Managed By"  = "Terraform"
      "Module"      = "terraform-environment-pipeline"
    }
  }
}
