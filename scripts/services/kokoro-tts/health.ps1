#Requires -Version 5.1
param(
    [int]$Port = $(if ($env:KOKORO_TTS_PORT) { [int]$env:KOKORO_TTS_PORT } else { 8300 })
)

$uri = "http://127.0.0.1:$Port/health"
$request = [System.Net.HttpWebRequest]::Create($uri)
$request.Method = 'GET'
$request.Timeout = 120000
$request.Proxy = $null
$request.UseDefaultCredentials = $false
try {
    $response = $request.GetResponse()
    $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
    $body = $reader.ReadToEnd()
    $reader.Close()
    $response.Close()
    Write-Output $body
    if ([int]$response.StatusCode -ge 200 -and [int]$response.StatusCode -lt 300) { exit 0 }
    exit 1
} catch [System.Net.WebException] {
    $resp = $_.Exception.Response
    if ($resp) {
        $reader = New-Object System.IO.StreamReader($resp.GetResponseStream())
        $body = $reader.ReadToEnd()
        $reader.Close()
        Write-Output $body
        $code = [int]$resp.StatusCode
        $resp.Close()
        if ($code -eq 503) { exit 2 }
    }
    Write-Error $_
    exit 1
}