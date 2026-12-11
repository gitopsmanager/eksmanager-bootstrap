# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
variable "shared_services_account_id" { type = string }
variable "ou_ids" { type = list(string) }

# Opt-in -- see aws/variables.tf. false sends both policies exactly as before.
variable "enable_environments" {
  type    = bool
  default = false
}
