# Copyright (c) 2026 GitOps Manager, S.L.
# SPDX-License-Identifier: Apache-2.0
# -----------------------------------------------------------------------------
# The sign-in roles of the environment workflows: one for
# environment-network.yml, one for environment-dns.yml. A GitHub-hosted run
# signs in to its role with GitHub OIDC, keeps its Terraform state under
# environments/ in the create's bucket, and hops from it into the
# environment's workload account as that workflow's own role there
# (EKSManagerEnvironmentNetworkRole / EKSManagerEnvironmentDnsRole, made by
# the StackSet: aws/'s enable_environments).
#
# Two roles, not one, so that neither workflow can do the other's work, and
# neither uses EKSManagerAdminRole, which is the agent's.
#
# What tells the workflows apart is the GitHub ENVIRONMENT the job declares
# (environment-network, environment-dns: setup creates both and restricts
# their deployment branches to main). A job in a GitHub environment presents
# the subject  repo:<org>/<repo>:environment:<name>  instead of a branch, and
# each role trusts exactly one. So what keeps a branch push from signing in is
# the environment's deployment-branch rule, not the token's subject: do not
# remove that rule.
#
# Each role holds, in the shared services account, only:
#   - its own unit's states (environments/<environment>/<unit>.tfstate)
#   - sts:AssumeRole on its one role in the workload accounts
#   - a read of the two cost-tag parameters
#   - the shared services end of what network.peering.create builds:
#       network  accept the peering to the shared services VPC, and the route
#                to the environment's VPC in that VPC's route tables
#       dns      associate the shared services VPC with the environment's
#                private zone
#
# The hop has two halves. The permission to assume is here; the other half,
# the workload roles trusting these, is the StackSet's. These must exist
# first: IAM refuses a trust naming a role that is not there.
# -----------------------------------------------------------------------------

locals {
  # GitHub's immutable subject-claim format when both ids are given, else the
  # legacy one. Identical to the local of the same name in the three iam/
  # modules.
  github_sub_repo = (var.github_owner_id != "" && var.github_repo_id != "") ? (
    "${split("/", var.github_repo)[0]}@${var.github_owner_id}/${split("/", var.github_repo)[1]}@${var.github_repo_id}"
  ) : var.github_repo

  # unit => its sign-in role, its GitHub environment and its workload role.
  # The names are fixed: the StackSet's trust, the SCP and the workflows name
  # them.
  units = {
    network = {
      role          = "EKSManagerEnvironmentNetworkGithubActionsRole"
      environment   = "environment-network"
      workload_role = "EKSManagerEnvironmentNetworkRole"
    }
    dns = {
      role          = "EKSManagerEnvironmentDnsGithubActionsRole"
      environment   = "environment-dns"
      workload_role = "EKSManagerEnvironmentDnsRole"
    }
  }

  shared_vpc_arn = "arn:aws:ec2:${var.region}:${var.shared_services_account_id}:vpc/${var.vpc_id}"

  # What every unit's role holds.
  common_statements = {
    for unit, u in local.units : unit => [
      {
        # Terraform lists its own state key, and nothing else in the bucket.
        Sid       = "StateBucket"
        Effect    = "Allow"
        Action    = ["s3:ListBucket"]
        Resource  = "arn:aws:s3:::${var.state_bucket}"
        Condition = { StringLike = { "s3:prefix" = ["environments/*/${unit}.tfstate", "environments/*/${unit}.tfstate.tflock"] } }
      },
      {
        # This unit's states and their locks: not the other unit's, and not
        # the clusters' (accounts/*), which stay the create's.
        Sid    = "StateObjects"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = [
          "arn:aws:s3:::${var.state_bucket}/environments/*/${unit}.tfstate",
          "arn:aws:s3:::${var.state_bucket}/environments/*/${unit}.tfstate.tflock",
        ]
      },
      {
        Sid      = "AssumeItsRoleInTheWorkloadAccounts"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole"]
        Resource = "arn:aws:iam::*:role/${u.workload_role}"
      },
      {
        # The optional cost tag, as the cluster create reads it.
        Sid    = "ReadTheCostTag"
        Effect = "Allow"
        Action = ["ssm:GetParameter"]
        Resource = [
          "arn:aws:ssm:${var.region}:${var.shared_services_account_id}:parameter/EKSManager/config/resource-tag-name",
          "arn:aws:ssm:${var.region}:${var.shared_services_account_id}:parameter/EKSManager/config/resource-tag-value",
        ]
      },
    ]
  }

  # The shared services end of network.peering.create.
  peering_statements = {
    network = [
      {
        Sid      = "ReadTheSharedServicesNetwork"
        Effect   = "Allow"
        Action   = ["ec2:DescribeVpcs", "ec2:DescribeVpcAttribute", "ec2:DescribeRouteTables", "ec2:DescribeVpcPeeringConnections"]
        Resource = "*"
      },
      {
        # Accept a peering whose accepter is the shared services VPC, and no
        # other VPC of this account. The request can only have come from a
        # workload role's CreateVpcPeeringConnection.
        Sid      = "AcceptPeeringIntoTheSharedServicesVpc"
        Effect   = "Allow"
        Action   = ["ec2:AcceptVpcPeeringConnection"]
        Resource = local.shared_vpc_arn
      },
      {
        Sid       = "AcceptPeeringConnection"
        Effect    = "Allow"
        Action    = ["ec2:AcceptVpcPeeringConnection"]
        Resource  = "arn:aws:ec2:${var.region}:${var.shared_services_account_id}:vpc-peering-connection/*"
        Condition = { ArnEquals = { "ec2:AccepterVpc" = local.shared_vpc_arn } }
      },
      {
        # This account's own tags on the connection (its Name): the
        # requester's tags are not visible from here.
        Sid      = "TagThePeeringConnection"
        Effect   = "Allow"
        Action   = ["ec2:CreateTags", "ec2:DeleteTags"]
        Resource = "arn:aws:ec2:${var.region}:${var.shared_services_account_id}:vpc-peering-connection/*"
      },
      {
        # The way back: a route to the environment's VPC in the shared
        # services VPC's route tables, and no other VPC's.
        Sid       = "RoutesInTheSharedServicesVpc"
        Effect    = "Allow"
        Action    = ["ec2:CreateRoute", "ec2:ReplaceRoute", "ec2:DeleteRoute"]
        Resource  = "arn:aws:ec2:${var.region}:${var.shared_services_account_id}:route-table/*"
        Condition = { ArnEquals = { "ec2:Vpc" = local.shared_vpc_arn } }
      },
    ]
    dns = [
      {
        Sid      = "ReadTheSharedServicesVpc"
        Effect   = "Allow"
        Action   = ["ec2:DescribeVpcs", "route53:ListHostedZonesByVPC"]
        Resource = "*"
      },
      {
        # The shared services VPC and an environment's private zone, which
        # that zone's account has authorized first. No other VPC.
        Sid      = "AssociateTheSharedServicesVpc"
        Effect   = "Allow"
        Action   = ["route53:AssociateVPCWithHostedZone", "route53:DisassociateVPCFromHostedZone"]
        Resource = ["arn:aws:route53:::hostedzone/*", local.shared_vpc_arn]
      },
      {
        Sid      = "PollChanges"
        Effect   = "Allow"
        Action   = ["route53:GetChange"]
        Resource = "arn:aws:route53:::change/*"
      },
    ]
  }
}

resource "aws_iam_role" "unit" {
  for_each = local.units
  name     = each.value.role

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = var.github_oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          # Only a job that declares this GitHub environment. The other
          # pipelines' roles pin refs/heads/main here; a job in a GitHub
          # environment has no branch in its subject, so main is enforced by
          # the environment's deployment-branch rule (setup), and checked
          # again by the workflow.
          "token.actions.githubusercontent.com:sub" = "repo:${local.github_sub_repo}:environment:${each.value.environment}"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "unit" {
  for_each = local.units
  name     = "EKSManagerEnvironment"
  role     = aws_iam_role.unit[each.key].id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = concat(local.common_statements[each.key], local.peering_statements[each.key])
  })
}
