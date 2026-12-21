#Requires -Version 5.1
param(
    [int]$Port = $(if ($env:SOULX_PORT) { [int]$env:SOULX_PORT } else { 8400 })
)

function Resolve-SoulxLoopbackHost {
    $raw = $env:SOULX_HOST
    if (-not $raw) {
        return '127.0.0.1'
    }
    $candidate = $raw.Trim()
    if ($candidate.Length -eq 0) {
        return '127.0.0.1'
    }
    if ($candidate -ieq 'localhost') {
        return 'localhost'
    }
    $parsed = $null
    if ([System.Net.IPAddress]::TryParse($candidate, [ref]$parsed)) {
        if ($parsed.IsIPv4MappedToIPv6) {
            $parsed = $parsed.MapToIPv4()
        }
        if ($parsed.Equals([System.Net.IPAddress]::Loopback) -or
            $parsed.Equals([System.Net.IPAddress]::IPv6Loopback)) {
            return $candidate
        }
        return '127.0.0.1'
    }
    return '127.0.0.1'
}

$loopbackHost = Resolve-SoulxLoopbackHost
if ($loopbackHost.Contains(':')) {
    $uriHost = "[$loopbackHost]"
} else {
    $uriHost = $loopbackHost
}
$uri = "http://${uriHost}:$Port/health"
$request = [System.Net.HttpWebRequest]::Create($uri)
$request.Method = 'GET'
$request.Timeout = 15000
$request.Proxy = $null
$request.UseDefaultCredentials = $false

try {
    $response = $request.GetResponse()
    $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
    try {
        $body = $reader.ReadToEnd()
    } finally {
        $reader.Close()
    }
    $response.Close()
    Write-Output $body
    if ([int]$response.StatusCode -ge 200 -and [int]$response.StatusCode -lt 300) { exit 0 }
    exit 1
} catch [System.Net.WebException] {
    $resp = $_.Exception.Response
    if ($resp) {
        $reader = New-Object System.IO.StreamReader($resp.GetResponseStream())
        try {
            $body = $reader.ReadToEnd()
        } finally {
            $reader.Close()
        }
        Write-Output $body
        $code = [int]$resp.StatusCode
        $resp.Close()
        if ($code -eq 503) { exit 2 }
    }
    Write-Error $_
    exit 1
}