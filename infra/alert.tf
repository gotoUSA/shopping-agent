# 003: something outside the server that looks at it once a minute and tells Slack.
# Everything here goes away with terraform destroy. The Slack address is not here (D7):
# `deploy/server/secrets.sh webhook` puts it in Parameter Store, only its name is used.

locals {
  alert_name     = "${local.name}-alert"
  alert_path     = "/${local.name}-alert" # deploy/server/secrets.sh writes here
  webhook_name   = "${local.alert_path}/slack_webhook"
  parameter_arns = "arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter"
}

# How often in a row it saw what, and whether it has said so (D5). Not a secret.
resource "aws_ssm_parameter" "alert_state" {
  name  = "${local.alert_path}/state"
  type  = "String"
  value = "{}"
  lifecycle {
    ignore_changes = [value] # the function writes it
  }
}

# Made here and not by Lambda, which would leave it behind after a destroy (D9).
resource "aws_cloudwatch_log_group" "alert" {
  name              = "/aws/lambda/${local.alert_name}"
  retention_in_days = 7
}

resource "aws_iam_role" "alert" {
  name = local.alert_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "alert" {
  name = "state-webhook-and-log"
  role = aws_iam_role.alert.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadStateAndWebhook"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = [aws_ssm_parameter.alert_state.arn, "${local.parameter_arns}${local.webhook_name}"]
      },
      {
        Sid      = "WriteState"
        Effect   = "Allow"
        Action   = "ssm:PutParameter"
        Resource = aws_ssm_parameter.alert_state.arn
      },
      {
        Sid       = "DecryptWebhook"
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = "*" # as in iam.tf: AWS's own key, narrowed by the condition
        Condition = { StringEquals = { "kms:ViaService" = "ssm.${var.region}.amazonaws.com" } }
      },
      {
        Sid      = "WriteLog" # and not make the group: it would come back after a destroy
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.alert.arn}:*"
      },
    ]
  })
}

data "archive_file" "alert" {
  type        = "zip"
  source_file = "${path.module}/alert/handler.py"
  output_path = "${path.module}/alert.zip"
}

resource "aws_lambda_function" "alert" {
  function_name    = local.alert_name
  description      = "Tells Slack when the server is broken and when it is fine again (003)"
  role             = aws_iam_role.alert.arn
  runtime          = "python3.13"
  handler          = "handler.handler"
  filename         = data.archive_file.alert.output_path
  source_code_hash = data.archive_file.alert.output_base64sha256
  memory_size      = 128
  timeout          = 40 # reading 10 s and Slack 10 s at most, and Parameter Store

  environment {
    variables = {
      SITE_ADDRESS      = local.site_address
      STATE_PARAMETER   = aws_ssm_parameter.alert_state.name
      WEBHOOK_PARAMETER = local.webhook_name
    }
  }

  depends_on = [aws_cloudwatch_log_group.alert, aws_iam_role_policy.alert]
}

# D5: no second try on its own, neither here nor in the schedule. It would count one
# look at the server twice.
resource "aws_lambda_function_event_invoke_config" "alert" {
  function_name                = aws_lambda_function.alert.function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 60
}

resource "aws_iam_role" "alert_schedule" {
  name = "${local.alert_name}-schedule"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "scheduler.amazonaws.com" }
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id } }
    }]
  })
}

resource "aws_iam_role_policy" "alert_schedule" {
  name = "call-the-function"
  role = aws_iam_role.alert_schedule.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.alert.arn
    }]
  })
}

resource "aws_scheduler_schedule" "alert" {
  name                = local.alert_name
  schedule_expression = "rate(1 minutes)"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.alert.arn
    role_arn = aws_iam_role.alert_schedule.arn
    retry_policy {
      maximum_retry_attempts       = 0
      maximum_event_age_in_seconds = 60
    }
  }

  depends_on = [aws_iam_role_policy.alert_schedule, aws_lambda_function_event_invoke_config.alert]
}
