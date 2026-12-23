locals {
  monitoring_enabled            = var.environment == "prod" ? 1 : 0
  alert_environment             = { Environment = var.environment }
  poller_slow_threshold_seconds = 50
  sns_topic_arn                 = try(aws_sns_topic.alerts[0].arn, "")
}

resource "aws_sns_topic" "alerts" {
  count = local.monitoring_enabled
  name  = "deviated-septa-prod-alerts"
  tags  = local.tags
}

resource "aws_sns_topic_subscription" "alerts_email" {
  count      = local.monitoring_enabled
  topic_arn  = aws_sns_topic.alerts[0].arn
  protocol   = "email"
  endpoint   = var.alert_email
  depends_on = [aws_sns_topic.alerts]
}

resource "aws_cloudwatch_metric_alarm" "poller_stale" {
  count               = local.monitoring_enabled
  alarm_name          = "deviated-septa-prod-poller-stale"
  alarm_description   = "PollerSuccess heartbeat missing"
  namespace           = "DeviatedSepta"
  metric_name         = "PollerSuccess"
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 2
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  dimensions          = local.alert_environment
  alarm_actions       = [aws_sns_topic.alerts[0].arn]
  ok_actions          = [aws_sns_topic.alerts[0].arn]
  tags                = local.tags
}

resource "aws_cloudwatch_metric_alarm" "poller_slow" {
  count               = local.monitoring_enabled
  alarm_name          = "deviated-septa-prod-poller-slow"
  alarm_description   = "Poller cycle duration exceeds ${local.poller_slow_threshold_seconds}s"
  namespace           = "DeviatedSepta"
  metric_name         = "CycleDurationSeconds"
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 2
  comparison_operator = "GreaterThanThreshold"
  threshold           = local.poller_slow_threshold_seconds
  treat_missing_data  = "notBreaching"
  dimensions          = local.alert_environment
  alarm_actions       = [aws_sns_topic.alerts[0].arn]
  ok_actions          = [aws_sns_topic.alerts[0].arn]
  tags                = local.tags
}

resource "aws_cloudwatch_metric_alarm" "archiver_stale" {
  count               = local.monitoring_enabled
  alarm_name          = "deviated-septa-prod-archiver-stale"
  alarm_description   = "ArchiverSuccess heartbeat missing"
  namespace           = "DeviatedSepta"
  metric_name         = "ArchiverSuccess"
  statistic           = "Maximum"
  period              = 3600
  evaluation_periods  = 2
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  dimensions          = local.alert_environment
  alarm_actions       = [aws_sns_topic.alerts[0].arn]
  ok_actions          = [aws_sns_topic.alerts[0].arn]
  tags                = local.tags
}

resource "aws_cloudwatch_metric_alarm" "feed_frozen" {
  count               = local.monitoring_enabled
  alarm_name          = "deviated-septa-prod-feed-frozen"
  alarm_description   = "SEPTA GTFS-RT feed timestamp is stale"
  namespace           = "DeviatedSepta"
  metric_name         = "FeedAgeSeconds"
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 2
  comparison_operator = "GreaterThanThreshold"
  threshold           = 900
  treat_missing_data  = "notBreaching"
  dimensions          = local.alert_environment
  alarm_actions       = [aws_sns_topic.alerts[0].arn]
  ok_actions          = [aws_sns_topic.alerts[0].arn]
  tags                = local.tags
}
