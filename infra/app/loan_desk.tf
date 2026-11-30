# Loan pre-qualification desk on AgentCore Runtime, speaking A2A. PLANNED, NOT DEPLOYED:
# everything here has count 0 until loan_desk_enabled = true (and the second pass has run, because
# the scope name needs the gateway URL), so merging this file changes nothing in AWS on its own.
#
#   customer's agent (LangGraph) -> Runtime (JWT authorizer: agent client + prequal scope)
#     -> JSON-RPC pass-through on port 9000 -> Strands + a2a-sdk executor (src/agentic_bank/lending)
#     -> task store: SQLite on Runtime session storage (/mnt/session)
#
# Same shape as the investigator (investigator.tf): code zip in the shared agent-code bucket, an
# agentic-bank-app-* role under the workload boundary, PUBLIC network. Differences: the protocol is
# A2A, callers authenticate with the customer's Cognito token (no IAM), and the role has no table
# rights at all. See docs/a2a.md.
#
# Cost: Runtime bills CPU only while it works, so idle is about $0; memory is billed while a session
# lives, hence idle_runtime_session_timeout 120 s and max_lifetime 30 minutes. Two small model calls
# per task on gpt-oss-120b (max_tokens 400): well under $0.001. The zip is ~37 MB.
#
# Before enabling (not done): add a scripts/build_loan_desk.sh step to .github/workflows/deploy.yml
# (the deploy builds only the AML zip today, and this file reads build/loan_desk.zip); apply
# infra/bootstrap first (boundary, apply role and plan role: see investigator.tf); run the deploy
# once so the gateway URL is stored (second pass), then set loan_desk_enabled = true. Session
# storage (filesystem_configuration) is a preview feature: confirm it in the region first.

variable "loan_desk_enabled" {
  description = "Deploy the loan desk A2A Runtime and the prequal scope."
  type        = bool
  default     = false
}

variable "loan_desk_zip" {
  description = "Path of the Runtime zip built by scripts/build_loan_desk.sh."
  type        = string
  default     = "../../build/loan_desk.zip"
}

locals {
  loan_desk       = var.loan_desk_enabled && local.second_pass ? 1 : 0
  loan_desk_model = "openai.gpt-oss-120b-1:0"
  cognito_oidc    = "https://cognito-idp.us-east-1.amazonaws.com/${aws_cognito_user_pool.customers.id}/.well-known/openid-configuration"
  loan_desk_name  = "agentic_bank_loan_desk" # the Runtime's ID is this name plus a random suffix
  # Built from the name, not the Runtime resource: the role must exist before the Runtime does.
  loan_desk_log_groups = "${format(local.arn, "logs")}:log-group:/aws/bedrock-agentcore/runtimes/${local.loan_desk_name}-*"
  prequal_scope        = "${local.stored_gateway_url}/prequal"
}

resource "aws_s3_object" "loan_desk" {
  count       = local.loan_desk
  bucket      = aws_s3_bucket.agent_code[0].id
  key         = "loan-desk/loan_desk.zip"
  source      = var.loan_desk_zip
  source_hash = filemd5(var.loan_desk_zip)
  depends_on  = [aws_s3_bucket_versioning.agent_code]
}

# --- execution role: one model, its own code and logs, workload tokens, and one read of the
# revocations table (the customer's kill switch, decision 0005). No other table rights. ---
data "aws_iam_policy_document" "loan_desk_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["${format(local.arn, "bedrock-agentcore")}:*"]
    }
  }
}

resource "aws_iam_role" "loan_desk" {
  count                = local.loan_desk
  name                 = "agentic-bank-app-loan-desk"
  assume_role_policy   = data.aws_iam_policy_document.loan_desk_trust.json
  permissions_boundary = local.boundary_arn
}

resource "aws_iam_role_policy" "loan_desk" {
  count = local.loan_desk
  name  = "prequalify-loans"
  role  = aws_iam_role.loan_desk[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "bedrock:InvokeModel", Resource = "arn:aws:bedrock:us-east-1::foundation-model/${local.loan_desk_model}" },
      { Effect = "Allow", Action = "dynamodb:GetItem", Resource = local.revocations_arn },
      { Effect = "Allow", Action = "s3:GetObject*", Resource = "${aws_s3_bucket.agent_code[0].arn}/${aws_s3_object.loan_desk[0].key}" },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"]
        Resource = [local.loan_desk_log_groups, "${local.loan_desk_log_groups}:*"]
      },
      {
        Effect = "Allow"
        Action = ["bedrock-agentcore:GetWorkloadAccessToken", "bedrock-agentcore:GetWorkloadAccessTokenForJWT", "bedrock-agentcore:GetWorkloadAccessTokenForUserId"]
        Resource = [
          "${format(local.arn, "bedrock-agentcore")}:workload-identity-directory/default",
          "${format(local.arn, "bedrock-agentcore")}:workload-identity-directory/default/workload-identity/${local.loan_desk_name}-*",
        ]
      },
    ]
  })
}

# --- the Runtime: code zip, arm64, Python 3.14, A2A protocol ---
resource "aws_bedrockagentcore_agent_runtime" "loan_desk" {
  count              = local.loan_desk
  agent_runtime_name = local.loan_desk_name
  description        = "Loan pre-qualification desk (A2A): the model interviews and explains; code decides."
  role_arn           = aws_iam_role.loan_desk[0].arn

  agent_runtime_artifact {
    code_configuration {
      entry_point = ["main.py"]
      runtime     = "PYTHON_3_14"
      code {
        s3 {
          bucket     = aws_s3_bucket.agent_code[0].id
          prefix     = aws_s3_object.loan_desk[0].key
          version_id = aws_s3_object.loan_desk[0].version_id
        }
      }
    }
  }

  network_configuration {
    network_mode = "PUBLIC"
  }

  protocol_configuration {
    server_protocol = "A2A"
  }

  # Cognito access tokens have no aud, so: the agent client and the prequal scope. The proof
  # client, or an agent token without the scope, is refused before our code runs.
  authorizer_configuration {
    custom_jwt_authorizer {
      discovery_url   = local.cognito_oidc
      allowed_clients = [aws_cognito_user_pool_client.agent[0].id]
      allowed_scopes  = [local.prequal_scope]
    }
  }

  # Hands the verified token to the executor, which reads sub and username from it.
  request_header_configuration {
    request_header_allowlist = ["Authorization"]
  }

  # One session per task. An idle session stops after 2 minutes; the same session id later gets a
  # fresh microVM, and the task comes back from SQLite on session storage.
  lifecycle_configuration = [{
    idle_runtime_session_timeout = 120
    max_lifetime                 = 1800
  }]

  filesystem_configuration {
    session_storage {
      mount_path = "/mnt/session"
    }
  }

  environment_variables = {
    DESK_MODE     = "runtime"
    DESK_MODEL    = "bedrock"
    DESK_MODEL_ID = local.loan_desk_model
    TASK_DB       = "/mnt/session/tasks.db"
    DESK_OIDC_URL = local.cognito_oidc
    DESK_SCOPE    = local.prequal_scope
    # Revocation is checked by the desk itself: the Runtime authorizer does not see the table.
    REVOCATIONS_TABLE_ARN = local.revocations_arn
  }

  depends_on = [aws_iam_role_policy.loan_desk]
}

# The proof finds the Runtime here, like it finds the gateway URL.
resource "aws_ssm_parameter" "loan_desk_runtime_arn" {
  count = local.loan_desk
  name  = "/agentic-bank/loan-desk-runtime-arn"
  type  = "String"
  value = aws_bedrockagentcore_agent_runtime.loan_desk[0].agent_runtime_arn
}

output "loan_desk_runtime_arn" {
  # Not through local.loan_desk: it derives from an SSM parameter, so Terraform marks it sensitive.
  value = try(aws_bedrockagentcore_agent_runtime.loan_desk[0].agent_runtime_arn, "")
}
