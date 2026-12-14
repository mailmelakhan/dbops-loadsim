# Load simulator infrastructure: ECS task definitions, baseline service, IAM.
# Slots into the prototype's Terraform (design section 11). Variables come from there.

variable "region" { type = string }
variable "ecs_cluster_arn" { type = string }
variable "private_subnet_ids" { type = list(string) }
variable "loadsim_security_group_id" { type = string }
variable "image" { type = string } # ECR image built from deploy/Dockerfile
variable "app_task_role_name" { type = string } # Streamlit app role: gets RunTask/StopTask
variable "fleet" {
  description = "Test databases: instance id => secrets"
  type = map(object({
    instance_arn      = string
    sim_rw_secret_arn = string
    admin_secret_arn  = string
  }))
}
variable "ops_store_secret_arn" { type = string }

data "aws_caller_identity" "me" {}

locals {
  sim_secrets   = [for d in values(var.fleet) : d.sim_rw_secret_arn]
  admin_secrets = [for d in values(var.fleet) : d.admin_secret_arn]
  instance_arns = [for d in values(var.fleet) : d.instance_arn]
  scrub_arn     = "arn:aws:rds:${var.region}:${data.aws_caller_identity.me.account_id}:db:*-scrub-*"
}

# --- RDS parameter group for the test fleet ------------------------------------
resource "aws_db_parameter_group" "fleet_pg16" {
  name   = "dbops-fleet-pg16"
  family = "postgres16"

  parameter {
    name         = "shared_preload_libraries"
    value        = "pg_stat_statements"
    apply_method = "pending-reboot"
  }
  parameter {
    name  = "track_activity_query_size"
    value = "4096"
    apply_method = "pending-reboot"
  }
  # Fixed, round max_connections so the connections alarm threshold is a known number,
  # and PG16 reserved slots so the agent and DB probe (pg_use_reserved_connections)
  # can still connect during connection_storm.
  parameter {
    name         = "max_connections"
    value        = "100"
    apply_method = "pending-reboot"
  }
  parameter {
    name         = "reserved_connections"
    value        = "5"
    apply_method = "pending-reboot"
  }
  parameter {
    name  = "log_lock_waits"
    value = "1"
  }
}
# Remember the tag on each target instance:  tags = { "dbops:simulation" = "allowed" }

# --- IAM ------------------------------------------------------------------------
data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "loadsim_exec" {
  name               = "dbops-loadsim-exec"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "loadsim_exec" {
  role       = aws_iam_role.loadsim_exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# Scenario + baseline tasks: sim_rw secrets only, read-only RDS/CloudWatch, own metric namespace.
data "aws_iam_policy_document" "loadsim" {
  statement {
    sid       = "DescribeFleet"
    actions   = ["rds:DescribeDBInstances", "rds:ListTagsForResource"]
    resources = local.instance_arns
  }
  statement {
    sid       = "ReadStorageMetrics"
    actions   = ["cloudwatch:GetMetricStatistics", "cloudwatch:GetMetricData"]
    resources = ["*"]
  }
  statement {
    sid       = "PublishSimulatorMetrics"
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["DBOps/Simulator"]
    }
  }
  statement {
    sid       = "SimSecretsOnly"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = concat(local.sim_secrets, [var.ops_store_secret_arn])
  }
}

resource "aws_iam_role" "loadsim" {
  name               = "dbops-loadsim-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy" "loadsim" {
  role   = aws_iam_role.loadsim.id
  policy = data.aws_iam_policy_document.loadsim.json
}

# Seed/reset task: also admin secrets, and deleting only *-scrub-* instances.
data "aws_iam_policy_document" "loadsim_admin" {
  source_policy_documents = [data.aws_iam_policy_document.loadsim.json]
  statement {
    sid       = "AdminSecrets"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = local.admin_secrets
  }
  statement {
    sid       = "ListForScrubSweep"
    actions   = ["rds:DescribeDBInstances"]
    resources = ["*"]
  }
  statement {
    sid       = "DeleteScrubInstancesOnly"
    actions   = ["rds:DeleteDBInstance"]
    resources = [local.scrub_arn]
  }
}

resource "aws_iam_role" "loadsim_admin" {
  name               = "dbops-loadsim-admin-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy" "loadsim_admin" {
  role   = aws_iam_role.loadsim_admin.id
  policy = data.aws_iam_policy_document.loadsim_admin.json
}

# The Streamlit app starts and stops scenario tasks (missing from design table 10.3).
data "aws_iam_policy_document" "app_runs_loadsim" {
  statement {
    actions   = ["ecs:RunTask"]
    resources = [aws_ecs_task_definition.loadsim.arn_without_revision, "${aws_ecs_task_definition.loadsim.arn_without_revision}:*"]
  }
  statement {
    actions   = ["ecs:StopTask", "ecs:DescribeTasks"]
    resources = ["*"]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [var.ecs_cluster_arn]
    }
  }
  statement {
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.loadsim.arn, aws_iam_role.loadsim_exec.arn]
  }
}

resource "aws_iam_role_policy" "app_runs_loadsim" {
  role   = var.app_task_role_name
  policy = data.aws_iam_policy_document.app_runs_loadsim.json
}

# --- ECS --------------------------------------------------------------------------
resource "aws_cloudwatch_log_group" "loadsim" {
  name              = "/dbops/loadsim"
  retention_in_days = 14
}

locals {
  container = {
    name      = "loadsim"
    image     = var.image
    essential = true
    command   = ["loadsim", "baseline"]
    environment = [
      { name = "AWS_REGION", value = var.region },
      { name = "LOADSIM_CONFIG", value = "/app/config/loadsim.yaml" },
    ]
    stopTimeout = 60 # time for a graceful scenario stop on SIGTERM
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.loadsim.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "loadsim"
      }
    }
  }
}

# cpu 1 vCPU / 2 GB is enough for 40 sessions or a 95% storm on a micro instance.
resource "aws_ecs_task_definition" "loadsim" {
  family                   = "dbops-loadsim"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 1024
  memory                   = 2048
  execution_role_arn       = aws_iam_role.loadsim_exec.arn
  task_role_arn            = aws_iam_role.loadsim.arn
  container_definitions    = jsonencode([local.container])
}

resource "aws_ecs_task_definition" "loadsim_admin" {
  family                   = "dbops-loadsim-admin"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.loadsim_exec.arn
  task_role_arn            = aws_iam_role.loadsim_admin.arn
  container_definitions    = jsonencode([merge(local.container, { command = ["loadsim", "--help"] })])
}

# Baseline runs 24/7 so CloudWatch has the 7-day history the anomaly alarm needs.
resource "aws_ecs_service" "baseline" {
  name            = "dbops-loadsim-baseline"
  cluster         = var.ecs_cluster_arn
  task_definition = aws_ecs_task_definition.loadsim.arn
  desired_count   = 1
  launch_type     = "FARGATE"
  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [var.loadsim_security_group_id]
    assign_public_ip = false
  }
}

output "loadsim_task_definition" { value = aws_ecs_task_definition.loadsim.family }
output "loadsim_admin_task_definition" { value = aws_ecs_task_definition.loadsim_admin.family }
