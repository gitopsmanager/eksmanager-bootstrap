# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
# Terraform (see terraform/README.md). One state per environment per unit, in
# the create's bucket:
#   s3://eksmanager-clusters-<shared services account>/environments/<environment>/network.tfstate
# supplied with -backend-config by environment-network.yml
# (scripts/run_terraform_stage.sh, STATE_KEY).
terraform {
  required_version = ">= 1.11.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }
}
