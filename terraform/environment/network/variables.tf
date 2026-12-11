# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
# Both come from build/environment/environment.auto.tfvars.json, written by
# scripts/environment.py prepare. The network and dns units take the same
# file; each declares the part it reads.

variable "environment" {
  description = "The validated environments/<name>.json: the workload account and region, and the network, peering and NAT switches."
  type = object({
    name       = string
    account_id = string
    region     = string
    network = object({
      create = bool
      cidr   = optional(string, "")
      peering = optional(object({
        create = bool
      }), { create = false })
    })
    nat = object({
      create = bool
    })
  })
}

variable "runtime" {
  description = "Values the workflow supplies: the workload role, the shared services account, region and VPC (the other end of the peering), and the optional cost tag."
  type = object({
    workload_role_name         = string
    shared_services_account_id = string
    shared_services_region     = string
    shared_services_vpc_id     = optional(string, "")
    cost_tag_name              = optional(string, "")
    cost_tag_value             = optional(string, "")
  })
}
