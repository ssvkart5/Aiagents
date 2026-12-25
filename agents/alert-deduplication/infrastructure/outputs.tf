output "webhook_url" {
  value = "${aws_apigatewayv2_api.api.api_endpoint}/webhook"
}
output "alerts_table" {
  value = aws_dynamodb_table.alerts.name
}
output "incidents_table" {
  value = aws_dynamodb_table.incidents.name
}
output "lambda_function" {
  value = aws_lambda_function.processor.function_name
}
