{{- define "pipecat.app.gatewayAuthority" -}}
{{- $prefix := printf "%s://" .scheme -}}
{{- $authority := regexFind `^[^/]+` (trimPrefix $prefix .url) -}}
{{- $label := `[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?` -}}
{{- $pattern := printf `^%s(\.%s)*\.?(:[1-9][0-9]{0,4})?$` $label $label -}}
{{- if or (not (hasPrefix $prefix .url)) (regexMatch `[\x00-\x20\x7f\\?#]` .url) (not (regexMatch $pattern $authority)) -}}
{{- fail (printf "Expected an unambiguous %s URL authority" (upper .scheme)) -}}
{{- end -}}
{{- $port := ternary 80 443 (eq .scheme "http") -}}
{{- with regexFind `:[0-9]+$` $authority -}}
{{- $port = atoi (trimPrefix ":" .) -}}
{{- end -}}
{{- if gt $port 65535 }}{{ fail "URL port must be at most 65535" }}{{ end -}}
{{- printf "%s:%d" (trimSuffix "." (lower (regexReplaceAll `:[0-9]+$` $authority ""))) $port -}}
{{- end -}}

{{- define "pipecat.app.rejectDictationSecret" -}}
{{- if hasPrefix "pipecat-stt-" (. | default "") }}{{ fail "Managed STT Secrets are reserved for the owning bot's STT caller" }}{{ end -}}
{{- end -}}

{{- define "pipecat.app.validateDictationBinding" -}}
{{- $bot := .bot }}
{{- if and .selected $bot.anonymous }}{{ fail "Managed STT dictation requires a protected bot" }}{{ end }}
{{- range $ref := list $bot.gatewaySecretRef $bot.iceSecretRef $bot.browserIceSecretRef (get ($bot.tts | default dict) "secretRef") (get ($bot.diarization | default dict) "secretRef") }}
{{- include "pipecat.app.rejectDictationSecret" (get ($ref | default dict) "name") }}
{{- end }}
{{- include "pipecat.app.rejectDictationSecret" (get ($bot.script | default dict) "secretName") }}
{{- $stt := $bot.stt | default dict }}
{{- $ref := $stt.secretRef | default dict }}
{{- $managedKey := hasPrefix "pipecat-stt-" (get $ref "name") }}
{{- if and $managedKey (not .selected) }}{{ fail "Managed STT requires the owning bot's key, gateway URL and model" }}{{ end }}
{{- if .selected }}
{{- $origin := .origin | default "" }}
{{- $authority := include "pipecat.app.gatewayAuthority" (dict "scheme" "https" "url" $origin) }}
{{- if not (regexMatch `^https://[^/]+/?$` $origin) }}{{ fail "Expected an unambiguous HTTPS gateway origin" }}{{ end }}
{{- if $stt }}
{{- $url := $stt.baseUrl | default "" }}
{{- $scheme := ternary "http" "https" (and (not (or $managedKey $stt.gateway)) (hasPrefix "http://" $url)) }}
{{- $endpointAuthority := include "pipecat.app.gatewayAuthority" (dict "scheme" $scheme "url" $url) }}
{{- $native := and (eq $authority $endpointAuthority) (eq (trimSuffix "/" (regexReplaceAll `^https://[^/]+` $url "")) "/self-hosted/api/v1") }}
{{- if $managedKey }}
{{- if or (ne $ref.name (printf "pipecat-stt-%s-key" $bot.id)) (ne $ref.key "apiKey") (not $native) (ne $stt.model "self-hosted/stt-general") }}{{ fail "Managed STT requires the owning bot's key, gateway URL and model" }}{{ end }}
{{- else if and $ref (or $stt.gateway (eq $authority $endpointAuthority)) }}
{{- fail "Gateway STT forbids a direct-worker key" }}
{{- else if and $stt.gateway (not $native) }}
{{- fail "Gateway STT requires the configured native HTTPS endpoint" }}
{{- end }}
{{- end }}
{{- else if and $stt.gateway $ref }}
{{- fail "Gateway STT forbids a direct-worker key" }}
{{- end }}
{{- end -}}

{{- define "pipecat.app.validateGatewaySpeech" -}}
{{- $bot := .bot }}
{{- $stt := $bot.stt | default dict }}
{{- $tts := $bot.tts | default dict }}
{{- $diarization := $bot.diarization | default dict }}
{{- if or (and $stt.gateway (not $stt.secretRef)) $tts.gateway $diarization.gateway }}
{{- if or $bot.anonymous (not .origin) }}{{ fail "Gateway speech requires a protected bot and gateway origin" }}{{ end }}
{{- $authority := include "pipecat.app.gatewayAuthority" (dict "scheme" "https" "url" .origin) }}
{{- with $bot.gatewayBaseUrl }}
{{- if ne (include "pipecat.app.gatewayAuthority" (dict "scheme" "https" "url" .)) $authority }}{{ fail "The chat base URL must use the same origin as gateway speech" }}{{ end }}
{{- $path := regexReplaceAll `/+$` (regexReplaceAll `^https://[^/]+` . "") "" }}
{{- if or (eq $path "/v1") (not (hasSuffix "/v1" $path)) }}{{ fail "Expected a bound gateway HTTPS API base URL" }}{{ end }}
{{- end }}
{{- range $speech := list $stt $tts }}
{{- if and $speech.gateway (not $speech.secretRef) }}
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
