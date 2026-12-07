{{- define "pipecat.app.gatewayAuthority" -}}
{{- $authority := trimPrefix "https://" (regexFind `^https://[^/]+` .) -}}
{{- if or (regexMatch `[\x00-\x20\x7f\\?#]` .) (not (regexMatch `^[A-Za-z0-9.-]+(:[1-9][0-9]{0,4})?$` $authority)) -}}
{{- fail "Expected an unambiguous HTTPS gateway URL" -}}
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
{{- $authority := include "pipecat.app.gatewayAuthority" .origin }}
{{- with $bot.gatewayBaseUrl }}
{{- if ne (include "pipecat.app.gatewayAuthority" .) $authority }}{{ fail "The chat base URL must use the same origin as gateway speech" }}{{ end }}
{{- $path := regexReplaceAll `/+$` (trimPrefix (regexFind `^https://[^/]+` .) .) "" }}
{{- if or (eq $path "/v1") (not (hasSuffix "/v1" $path)) }}{{ fail "Expected a bound gateway HTTPS API base URL" }}{{ end }}
{{- end }}
{{- $origin := trimSuffix "/" .origin }}
{{- $native := printf "%s/self-hosted/api/v1" $origin }}
{{- range $speech := list $stt $tts }}
{{- if and $speech.gateway (ne (trimSuffix "/" $speech.baseUrl) $native) }}{{ fail "Gateway speech requires the configured native HTTPS endpoint" }}{{ end }}
{{- end }}
{{- $stream := printf "wss://%s/self-hosted/api/v1/audio/diarization/stream" (trimPrefix "https://" $origin) }}
{{- if and $diarization.gateway (ne $diarization.url $stream) }}{{ fail "Gateway diarization requires the configured native WSS endpoint" }}{{ end }}
{{- end }}
{{- end -}}
