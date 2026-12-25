variable "aws_region" {
  type    = string
  default = "ap-south-1"
}
variable "name_prefix" {
  type    = string
  default = "sre-alert-dedup"
}
variable "webhook_token" {
  type      = string
  sensitive = true
}
variable "enable_ai" {
  type    = bool
  default = false
}
variable "bedrock_model_id" {
  type    = string
  default = ""
}
variable "bedrock_model_arn" {
  type    = string
  default = ""
}
variable "ai_confidence_threshold" {
  type    = number
  default = 0.92
}
variable "correlation_window_minutes" {
  type    = number
  default = 15
}
