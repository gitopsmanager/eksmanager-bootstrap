# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
# Both come from build/environment/environment.auto.tfvars.json, written by
# scripts/environment.py prepare. The network and dns units take the same
# file; each declares the part it reads.

variable "environment" {
  description = "The validated environments/<name>.json: the workload account and region, and the DNS switches, with the zone name and the VPC resolved."
  type = object({
    name       = string
    account_id = string
    region     = string
    dns = object({
      # <name>.aws.<domain>: the public and the private zone carry the same
      # name (split horizon, as example-hosted-zones.json shows).
      zone_name = string
      # The VPC the private zone answers in: the one terraform/environment/network
      # made (from environments/<name>.outputs.json) or the one the file names.
      vpc_id = optional(string, "")
      # zone_id: an existing zone to use instead, when create is false. Empty: none.
      public_zone = object({
        create  = bool
        zone_id = optional(string, "")
      })
      private_zone = object({
        create  = bool
        zone_id = optional(string, "")
      })
      roles = object({
        create = bool
      })
      # The shared services VPC is also associated with a private zone made
      # here: on when the environment's network is peered with it
      # (network.peering.create), so what runs there resolves the clusters'
      # private names.
      associate_shared_services_vpc = optional(bool, false)
    })
  })
}

variable "runtime" {
  description = "Values the workflow supplies: the workload role, the shared services account (whose EKSManagerLetsEncryptRole the cert-manager role trusts), its region and VPC, and the optional cost tag."
  type = object({
    workload_role_name         = string
    shared_services_account_id = string
    shared_services_region     = string
    shared_services_vpc_id     = optional(string, "")
    cost_tag_name              = optional(string, "")
    cost_tag_value             = optional(string, "")
  })
}
