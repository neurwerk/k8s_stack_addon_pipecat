{{- define "pipecat.app.gatewayAuthority" -}}
{{- $prefix := printf "%s://" .scheme -}}
{{- $authority := regexFind `^[^/]+` (trimPrefix $prefix .url) -}}
{{- if or (not (hasPrefix $prefix .url)) (regexMatch `[\x00-\x20\x7f\\?#]` .url) (not (regexMatch `^[A-Za-z0-9.-]+(:[1-9][0-9]{0,4})?$` $authority)) -}}
{{- fail (printf "Expected an unambiguous %s gateway URL" (upper .scheme)) -}}
{{- end -}}
{{- $port := trimPrefix ":" (regexFind `:[0-9]+$` $authority) -}}
{{- if gt (atoi $port) 65535 }}{{ fail "Gateway port must be at most 65535" }}{{ end -}}
{{- trimSuffix ":443" (lower $authority) -}}
{{- end -}}

{{- define "pipecat.app.validateGatewaySpeech" -}}
{{- $bot := .bot }}
{{- $stt := $bot.stt | default dict }}
{{- $tts := $bot.tts | default dict }}
{{- $diarization := $bot.diarization | default dict }}
{{- if or $stt.gateway $tts.gateway $diarization.gateway }}
{{- if or $bot.anonymous (not .origin) }}{{ fail "Gateway speech requires a protected bot and gateway origin" }}{{ end }}
{{- $authority := include "pipecat.app.gatewayAuthority" (dict "scheme" "https" "url" .origin) }}
{{- with $bot.gatewayBaseUrl }}
{{- if ne (include "pipecat.app.gatewayAuthority" (dict "scheme" "https" "url" .)) $authority }}{{ fail "The chat base URL must use the same origin as gateway speech" }}{{ end }}
{{- $path := regexReplaceAll `/+$` (regexReplaceAll `^https://[^/]+` . "") "" }}
{{- if or (eq $path "/v1") (not (hasSuffix "/v1" $path)) }}{{ fail "Expected a bound gateway HTTPS API base URL" }}{{ end }}
{{- end }}
{{- range $speech := list $stt $tts }}
{{- if $speech.gateway }}
{{- $endpointAuthority := include "pipecat.app.gatewayAuthority" (dict "scheme" "https" "url" $speech.baseUrl) }}
{{- $path := trimSuffix "/" (regexReplaceAll `^https://[^/]+` $speech.baseUrl "") }}
{{- if or (ne $endpointAuthority $authority) (ne $path "/self-hosted/api/v1") }}{{ fail "Gateway speech requires the configured native HTTPS endpoint" }}{{ end }}
{{- end }}
{{- end }}
{{- if $diarization.gateway }}
{{- $endpointAuthority := include "pipecat.app.gatewayAuthority" (dict "scheme" "wss" "url" $diarization.url) }}
{{- $path := regexReplaceAll `^wss://[^/]+` $diarization.url "" }}
{{- if or (ne $endpointAuthority $authority) (ne $path "/self-hosted/api/v1/audio/diarization/stream") }}{{ fail "Gateway diarization requires the configured native WSS endpoint" }}{{ end }}
{{- end }}
{{- end }}
{{- end -}}
