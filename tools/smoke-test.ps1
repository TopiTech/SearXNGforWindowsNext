try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
} catch [System.IO.IOException] {
}
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$ErrorActionPreference = "Stop"

$port = if ($env:SEARXNG_PORT) { $env:SEARXNG_PORT } else { "8888" }
$base = if ($env:SEARXNG_BASE_URL) { $env:SEARXNG_BASE_URL } else { "http://127.0.0.1:$port" }
$base = $base.TrimEnd("/")
$scriptDir = Split-Path -Parent $PSCommandPath
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $scriptDir "..")).Path

Write-Host "Smoke Test: SearXNG for Windows" -ForegroundColor Cyan
Write-Host "================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "Target: $base" -ForegroundColor Gray
Write-Host ""

# Helper: Verify an expected HTTP status code, including WebException responses.
function Assert-HttpStatusCode {
    param(
        [string]$Uri,
        [int]$ExpectedStatusCode,
        [string]$Label,
        [string]$Method = "GET",
        [object]$Body = $null,
        [string]$ContentType = $null
    )

    $statusCode = 0
    try {
        $requestArgs = @{
            Uri = $Uri
            UseBasicParsing = $true
            ErrorAction = "Stop"
            Method = $Method
            TimeoutSec = 30
        }
        if ($null -ne $Body) {
            $requestArgs["Body"] = $Body
        }
        if ($ContentType) {
            $requestArgs["ContentType"] = $ContentType
        }
        $response = Invoke-WebRequest @requestArgs
        $statusCode = [int]$response.StatusCode
    }
    catch {
        if ($_.Exception -and $_.Exception.Response) {
            $statusCode = [int]$_.Exception.Response.StatusCode
        }
        else {
            throw "FAIL: $Label failed before an HTTP response was received: $($_.Exception.Message)"
        }
    }

    if ($statusCode -eq $ExpectedStatusCode) {
        Write-Host "  [OK] $Label returned $statusCode" -ForegroundColor Green
        return
    }
    throw "[FAIL] $Label expected $ExpectedStatusCode, got $statusCode"
}

# Helper: Verify HTTP 400 (SSRF blocked).
function Assert-Blocked {
    param([string]$Uri, [string]$Label)
    Write-Host "Testing SSRF block ($Label)..." -ForegroundColor Yellow
    Assert-HttpStatusCode -Uri $Uri -ExpectedStatusCode 400 -Label $Label
}

# Helper: Verify a JSON-like object has a non-null, non-blank property (allows 0 or empty array).
function Assert-JsonProperty {
    param([object]$Value, [string]$PropertyName, [string]$Label)
    if ($null -eq $Value -or -not ($Value.PSObject.Properties.Name -contains $PropertyName)) {
        throw "$Label returned no '$PropertyName' property"
    }
    $propVal = $Value.$PropertyName
    if ($null -eq $propVal -or ($propVal -is [string] -and [string]::IsNullOrWhiteSpace($propVal))) {
        throw "$Label returned empty '$PropertyName'"
    }
}

# Helper: Verify a value is one of an allowed set.
function Assert-In {
    param([string]$Value, [string[]]$Allowed, [string]$Label)
    if ($Allowed -notcontains $Value) {
        $msg = "${Label}: expected one of [$($Allowed -join ', ')], got '$Value'"
        throw $msg
    }
}

try {
    # Test 1: Root page
    Write-Host "Test 1: Root page..." -ForegroundColor Cyan
    $rootResponse = Invoke-WebRequest -Uri $base -UseBasicParsing -TimeoutSec 30 -ErrorAction Stop
    if ($rootResponse.StatusCode -ne 200) {
        throw "[FAIL] Root page expected 200, got $($rootResponse.StatusCode)"
    }
    if ($rootResponse.Content -notmatch 'id="q"[^>]*aria-label="[^"]+"') {
        throw "[FAIL] Root page search input has no accessible name"
    }
    Write-Host "  [OK] Root page returned 200 with an accessible search input" -ForegroundColor Green
    Write-Host ""

    # Test 2: Standard JSON API
    Write-Host "Test 2: Standard JSON API..." -ForegroundColor Cyan
    $jsonUri = "$base/search?q=test&format=json"
    Assert-HttpStatusCode -Uri $jsonUri -ExpectedStatusCode 200 -Label "Standard JSON API"
    Write-Host ""

    # Test 3: json_lite API (GenAI optimized)
    Write-Host "Test 3: json_lite API (GenAI optimized)..." -ForegroundColor Cyan
    $liteUri = "$base/search?q=SearXNG&format=json_lite"
    $liteResponse = (Invoke-WebRequest -Uri $liteUri -UseBasicParsing -TimeoutSec 30 -ErrorAction Stop).Content
    $lite = $liteResponse | ConvertFrom-Json
    Assert-JsonProperty -Value $lite -PropertyName "results" -Label "json_lite API"
    $resultCount = @($lite.results).Count
    Write-Host "  [OK] Status 200, $resultCount result(s)" -ForegroundColor Green
    if ($resultCount -gt 0) {
        $firstResult = $lite.results[0]
        $expectedFields = @("title", "url", "content", "source")
        foreach ($field in $expectedFields) {
            if (-not ($firstResult.PSObject.Properties.Name -contains $field)) {
                throw "json_lite result missing required field: $field"
            }
        }
        Write-Host "  [OK] All required fields present (title, url, content, source)" -ForegroundColor Green
        Write-Host "  Sample result keys: $(@($firstResult.PSObject.Properties.Name | Select-Object -First 3) -join ', ')" -ForegroundColor Gray
    }
    Write-Host ""

    # Test 4: /scrape API (Form POST)
    Write-Host "Test 4: /scrape endpoint (Form POST)..." -ForegroundColor Cyan
    $scrapeForm = Invoke-RestMethod -Method Post -Uri "$base/scrape" -Body @{ url = "https://example.com" } -TimeoutSec 30 -ErrorAction Stop
    Assert-JsonProperty -Value $scrapeForm -PropertyName "content" -Label "Scrape API (Form)"
    $contentLen = $scrapeForm.content.Length
    Write-Host "  [OK] Content extracted: $contentLen chars" -ForegroundColor Green
    Write-Host ""

    # Test 5: /scrape API (JSON POST)
    Write-Host "Test 5: /scrape endpoint (JSON POST)..." -ForegroundColor Cyan
    $scrapeJson = Invoke-RestMethod -Method Post -Uri "$base/scrape" `
        -Body (@{ url = "https://example.com" } | ConvertTo-Json) `
        -ContentType "application/json" -TimeoutSec 30 -ErrorAction Stop
    Assert-JsonProperty -Value $scrapeJson -PropertyName "content" -Label "Scrape API (JSON)"
    Write-Host "  [OK] Content extracted: $($scrapeJson.content.Length) chars" -ForegroundColor Green
    Write-Host ""

    # Test 6: /scrape API (GET)
    Write-Host "Test 6: /scrape endpoint (GET query param)..." -ForegroundColor Cyan
    $scrapeGet = Invoke-RestMethod -Method Get -Uri "$base/scrape?url=https://example.com" -TimeoutSec 30 -ErrorAction Stop
    Assert-JsonProperty -Value $scrapeGet -PropertyName "content" -Label "Scrape API (GET)"
    Write-Host "  [OK] Content extracted: $($scrapeGet.content.Length) chars" -ForegroundColor Green
    Write-Host ""

    # Test 7+: SSRF Protection Matrix
    Write-Host "Test 7+: SSRF Protection" -ForegroundColor Cyan
    Assert-Blocked -Uri "$base/scrape?url=http://127.0.0.1/" -Label "loopback IP (127.0.0.1)"
    Assert-Blocked -Uri "$base/scrape?url=http://localhost/" -Label "bare reserved host (localhost)"
    Assert-Blocked -Uri "$base/scrape?url=http://0.0.0.0/" -Label "unspecified address (0.0.0.0)"
    Assert-Blocked -Uri "$base/scrape?url=http://169.254.169.254/" -Label "cloud metadata / link-local (169.254.169.254)"
    Assert-Blocked -Uri "$base/scrape?url=http://192.168.1.1/" -Label "private range (192.168.x.x)"
    Assert-Blocked -Uri "$base/scrape?url=http://127.0.0.1.nip.io/" -Label "hostname to localhost (nip.io)"
    Assert-Blocked -Uri "$base/scrape?url=http://[::1]/" -Label "IPv6 loopback (::1)"
    Assert-Blocked -Uri "$base/scrape?url=http://[fe80::1]/" -Label "IPv6 link-local"
    Assert-Blocked -Uri "$base/scrape?url=http://224.0.0.1/" -Label "IPv4 multicast (224.0.0.1)"
    Assert-Blocked -Uri "$base/scrape?url=http://[ff02::1]/" -Label "IPv6 multicast (ff02::1)"
    Assert-Blocked -Uri "$base/scrape?url=http://[::ffff:127.0.0.1]/" -Label "IPv4-mapped loopback"
    Assert-Blocked -Uri "$base/scrape?url=http://[::ffff:224.0.0.1]/" -Label "IPv4-mapped multicast"
    Assert-Blocked -Uri "$base/scrape?url=http://[2002:7f00:1::]/" -Label "6to4 loopback (2002:7f00:1::)"
    Assert-Blocked -Uri "$base/scrape?url=http://[::127.0.0.1]/" -Label "IPv4-compatible loopback (::127.0.0.1)"
    Assert-Blocked -Uri "$base/scrape?url=http://local/" -Label "bare reserved host (local)"
    Assert-Blocked -Uri "$base/scrape?url=http://internal/" -Label "bare reserved host (internal)"
    Assert-Blocked -Uri "$base/scrape?url=http://router.localdomain/" -Label "reserved TLD (.localdomain)"
    Assert-Blocked -Uri "$base/scrape?url=http://gateway.intranet/" -Label "reserved TLD (.intranet)"
    Assert-Blocked -Uri "$base/scrape?url=http://nas.private/" -Label "reserved TLD (.private)"
    Assert-Blocked -Uri "$base/scrape?url=http://router.arpa/" -Label "reserved TLD (.arpa)"
    Assert-Blocked -Uri "$base/scrape?url=http://1.0.0.127.in-addr.arpa/" -Label "reserved TLD (.in-addr.arpa)"
    Assert-Blocked -Uri "$base/scrape?url=file:///etc/passwd" -Label "file:// scheme"
    Assert-Blocked -Uri "$base/scrape?url=gopher://127.0.0.1:6379/" -Label "gopher:// scheme"
    Assert-Blocked -Uri "$base/scrape?url=ftp://example.com/test" -Label "ftp:// scheme"
    Assert-Blocked -Uri "$base/scrape?url=ws://example.com/socket" -Label "ws:// scheme"
    Assert-Blocked -Uri "$base/scrape?url=javascript:alert(1)" -Label "javascript: scheme"
    Assert-Blocked -Uri "$base/scrape?url=data:text/html,test" -Label "data: scheme"
    Assert-Blocked -Uri "$base/scrape?url=http://2130706433/" -Label "integer loopback (2130706433)"
    Assert-Blocked -Uri "$base/scrape?url=http://127.1/" -Label "shorthand loopback (127.1)"
    Assert-Blocked -Uri "$base/scrape?url=http://0177.0.0.1/" -Label "octal loopback (0177.0.0.1)"
    Assert-Blocked -Uri "$base/scrape?url=http://017700000001/" -Label "un-dotted octal loopback (017700000001)"
    Assert-Blocked -Uri "$base/scrape?url=http://999999999999/" -Label "invalid numeric host (999999999999)"
    Assert-Blocked -Uri "$base/scrape?url=http://127%E3%80%820%E3%80%820%E3%80%821/" -Label "Unicode ideographic dot loopback (127。0。0。1)"
    Assert-Blocked -Uri "$base/scrape?url=http://127%EF%BC%8E0%EF%BC%8E0%EF%BC%8E1/" -Label "Unicode fullwidth dot loopback (127．0．0．1)"
    Assert-Blocked -Uri "$base/scrape?url=http://127%EF%BD%A10%EF%BD%A10%EF%BD%A11/" -Label "Unicode halfwidth dot loopback (127｡0｡0｡1)"
    Assert-Blocked -Uri "$base/scrape?url=http://[::1]:80/" -Label "bracketed IPv6 loopback with port ([::1]:80)"
    Write-Host ""

    # Test 28: Autocomplete endpoint
    Write-Host "Test 28: Autocomplete endpoint..." -ForegroundColor Cyan
    $acUri = "$base/autocompleter?q=python"
    $acResponse = Invoke-WebRequest -Uri $acUri -UseBasicParsing -TimeoutSec 30 -ErrorAction Stop
    if ($acResponse.StatusCode -eq 200) {
        Write-Host "  [OK] Autocompleter returned 200" -ForegroundColor Green
    } else {
        throw "[FAIL] Autocompleter returned $($acResponse.StatusCode)"
    }
    Write-Host ""

    # Test 29: Scrape validation - missing, invalid-type, and malformed URL
    Write-Host "Test 29: /scrape error handling (missing, invalid-type, malformed URL)..." -ForegroundColor Cyan
    Assert-HttpStatusCode -Uri "$base/scrape" -ExpectedStatusCode 400 -Label "Scrape missing URL"
    Assert-HttpStatusCode -Uri "$base/scrape" -Method Post -Body '{"url": 12345}' -ContentType "application/json" -ExpectedStatusCode 400 -Label "Scrape invalid URL type"
    Assert-HttpStatusCode -Uri "$base/scrape?url=http%3A%2F%2F%5B%3A%3A1" -ExpectedStatusCode 400 -Label "Scrape malformed URL"
    Assert-HttpStatusCode -Uri "$base/scrape?url=http://example.com:0/" -ExpectedStatusCode 400 -Label "Scrape port 0 blocked"
    Assert-HttpStatusCode -Uri "$base/scrape?url=http://user:pass@example.com/" -ExpectedStatusCode 400 -Label "Scrape credentials blocked"
    Assert-HttpStatusCode -Uri "$base/scrape?url=http://127.0.0.1%5Cexample.com/" -ExpectedStatusCode 400 -Label "Scrape backslash blocked"
    Write-Host ""

    # Test 30: json_lite with empty query (server should reject with 400 "No query")
    Write-Host "Test 30: json_lite with empty query..." -ForegroundColor Cyan
    $emptyUri = "$base/search?q=&format=json_lite"
    Assert-HttpStatusCode -Uri $emptyUri -ExpectedStatusCode 400 -Label "json_lite rejects empty query"
    Write-Host ""

    # Test 31: Healthcheck endpoint
    Write-Host "Test 31: Healthcheck endpoint..." -ForegroundColor Cyan
    $hcResponse = Invoke-WebRequest -Uri "$base/healthz" -UseBasicParsing -TimeoutSec 30 -ErrorAction Stop
    Assert-In -Value $hcResponse.Content.Trim() -Allowed @("OK") -Label "Healthcheck body"
    Write-Host "  [OK] /healthz returned OK" -ForegroundColor Green
    Write-Host ""

    # Test 32: Preferences page (Settings integration)
    Write-Host "Test 32: Preferences page (Settings integration)..." -ForegroundColor Cyan
    $prefResponse = Invoke-WebRequest -Uri "$base/preferences" -UseBasicParsing -TimeoutSec 30 -ErrorAction Stop
    if ($prefResponse.StatusCode -eq 200 -and ($prefResponse.Content -match 'id="tab-settings"' -or $prefResponse.Content -match 'id="pref-hash-input"')) {
        Write-Host "  [OK] /preferences returned 200 with Settings integration" -ForegroundColor Green
    } else {
        throw "[FAIL] /preferences returned unexpected response"
    }
    Write-Host ""

    # Test 33: CLI healthcheck
    Write-Host "Test 33: SearXNG CLI health check..." -ForegroundColor Cyan
    $pythonExe = Join-Path $repoRoot "python\python.exe"
    $cliPy = Join-Path $repoRoot "tools\searxng_cli.py"
    if (Test-Path -LiteralPath $pythonExe) {
        $cliHealthRaw = & $pythonExe $cliPy --base-url $base health --json | Out-String
        if ($LASTEXITCODE -ne 0) {
            throw "[FAIL] CLI health command exited with code $LASTEXITCODE"
        }
        $cliHealth = $cliHealthRaw | ConvertFrom-Json
        if (-not $cliHealth.healthy) {
            throw "[FAIL] CLI health check failed: $($cliHealth.status)"
        }
        Write-Host "  [OK] CLI health check passed: $($cliHealth.status)" -ForegroundColor Green
        Write-Host ""

        # Test 34: CLI search
        Write-Host "Test 34: SearXNG CLI search..." -ForegroundColor Cyan
        $cliSearchRaw = & $pythonExe $cliPy --base-url $base search "SearXNG" -n 2 --json | Out-String
        if ($LASTEXITCODE -ne 0) {
            throw "[FAIL] CLI search command exited with code $LASTEXITCODE"
        }
        $cliSearch = $cliSearchRaw | ConvertFrom-Json
        if ($cliSearch.error) {
            throw "[FAIL] CLI search returned error: $($cliSearch.error)"
        }
        Assert-JsonProperty -Value $cliSearch -PropertyName "results" -Label "CLI search"
        Write-Host "  [OK] CLI search returned $(@($cliSearch.results).Count) result(s)" -ForegroundColor Green

        $cliSearchNoHlRaw = & $pythonExe $cliPy --base-url $base search "SearXNG" --depth advanced --no-highlights -n 2 --json | Out-String
        if ($LASTEXITCODE -ne 0) {
            throw "[FAIL] CLI deep search command exited with code $LASTEXITCODE"
        }
        $cliSearchNoHl = $cliSearchNoHlRaw | ConvertFrom-Json
        if ($cliSearchNoHl.error) {
            throw "[FAIL] CLI search with --no-highlights returned error: $($cliSearchNoHl.error)"
        }
        Write-Host "  [OK] CLI unified search with --no-highlights returned $(@($cliSearchNoHl.results).Count) result(s)" -ForegroundColor Green
        Write-Host ""

        # Test 35: CLI scrape
        Write-Host "Test 35: SearXNG CLI scrape..." -ForegroundColor Cyan
        $cliScrapeRaw = & $pythonExe $cliPy --base-url $base scrape "https://example.com" -m 200 --json | Out-String
        if ($LASTEXITCODE -ne 0) {
            throw "[FAIL] CLI scrape command exited with code $LASTEXITCODE"
        }
        $cliScrape = $cliScrapeRaw | ConvertFrom-Json
        if ($cliScrape.error) {
            throw "[FAIL] CLI scrape returned error: $($cliScrape.error)"
        }
        Assert-JsonProperty -Value $cliScrape -PropertyName "content" -Label "CLI scrape"
        Write-Host "  [OK] CLI scrape extracted $($cliScrape.content.Length) chars" -ForegroundColor Green
        Write-Host ""
    } else {
        Write-Host "  [SKIP] Embedded Python not found at $pythonExe, skipping CLI tests" -ForegroundColor Yellow
        Write-Host ""
    }

    # Test 36: AI-First WebUI (/ai) and progressive enhancement assets
    Write-Host "Test 36: AI-First WebUI (/ai) & embed assets..." -ForegroundColor Cyan
    $aiResponse = Invoke-WebRequest -Uri "$base/ai" -UseBasicParsing -TimeoutSec 30 -ErrorAction Stop
    if ($aiResponse.StatusCode -ne 200 -or $aiResponse.Content -notmatch 'id="q"[^>]*aria-label="[^"]+"') {
        throw "[FAIL] /ai WebUI returned unexpected response"
    }
    Assert-HttpStatusCode -Uri "$base/ai/embed.css" -ExpectedStatusCode 200 -Label "AI embed CSS"
    Assert-HttpStatusCode -Uri "$base/ai/embed.js" -ExpectedStatusCode 200 -Label "AI embed JS"
    Write-Host "  [OK] /ai WebUI returned 200 with accessible search input and embed assets" -ForegroundColor Green
    Write-Host ""

    # Test 37: /api/ai_info endpoint
    Write-Host "Test 37: /api/ai_info endpoint..." -ForegroundColor Cyan
    $aiInfo = Invoke-RestMethod -Method Get -Uri "$base/api/ai_info" -TimeoutSec 30 -ErrorAction Stop
    Assert-JsonProperty -Value $aiInfo -PropertyName "endpoints" -Label "/api/ai_info"
    Assert-JsonProperty -Value $aiInfo -PropertyName "snippets" -Label "/api/ai_info"
    Write-Host "  [OK] /api/ai_info returned endpoint metadata and MCP/CLI snippets" -ForegroundColor Green
    Write-Host ""

    # Test 38: /deep_search endpoint (JSON + validation)
    Write-Host "Test 38: /deep_search endpoint..." -ForegroundColor Cyan
    Assert-HttpStatusCode -Uri "$base/deep_search?q=" -ExpectedStatusCode 400 -Label "/deep_search rejects empty query"
    $deepResp = Invoke-RestMethod -Method Get -Uri "$base/deep_search?q=SearXNG&count=2&max_tokens=1500" -TimeoutSec 30 -ErrorAction Stop
    Assert-JsonProperty -Value $deepResp -PropertyName "markdown" -Label "/deep_search"
    Assert-JsonProperty -Value $deepResp -PropertyName "rag_prompt" -Label "/deep_search"
    Write-Host "  [OK] /deep_search returned $(@($deepResp.results).Count) result(s) (~$($deepResp.estimated_tokens) tokens)" -ForegroundColor Green
    Write-Host ""

    # Test 39: /api/scrape_analyze endpoint
    Write-Host "Test 39: /api/scrape_analyze endpoint..." -ForegroundColor Cyan
    Assert-Blocked -Uri "$base/api/scrape_analyze?url=http://127.0.0.1/" -Label "/api/scrape_analyze SSRF block"
    $scrapeAnalyze = Invoke-RestMethod -Method Get -Uri "$base/api/scrape_analyze?url=https://example.com&q=example" -TimeoutSec 30 -ErrorAction Stop
    Assert-JsonProperty -Value $scrapeAnalyze -PropertyName "content" -Label "/api/scrape_analyze"
    Write-Host "  [OK] /api/scrape_analyze extracted $($scrapeAnalyze.char_count) chars (~$($scrapeAnalyze.estimated_tokens) tokens)" -ForegroundColor Green
    Write-Host ""

    # Test 40: /api/retrieval endpoint (GenAI Structured Schema)
    Write-Host "Test 40: /api/retrieval endpoint..." -ForegroundColor Cyan
    Assert-HttpStatusCode -Uri "$base/api/retrieval?q=" -ExpectedStatusCode 400 -Label "/api/retrieval rejects empty query"
    $retResp = Invoke-RestMethod -Method Get -Uri "$base/api/retrieval?q=SearXNG&mode=fast&count=2" -TimeoutSec 30 -ErrorAction Stop
    Assert-JsonProperty -Value $retResp -PropertyName "schema_version" -Label "/api/retrieval"
    Assert-JsonProperty -Value $retResp -PropertyName "query" -Label "/api/retrieval"
    Assert-JsonProperty -Value $retResp -PropertyName "results" -Label "/api/retrieval"
    Write-Host "  [OK] /api/retrieval returned $(@($retResp.results).Count) result(s) (schema_version: $($retResp.schema_version))" -ForegroundColor Green
    Write-Host ""

    # Test 41: /api/settings/engines endpoint
    Write-Host "Test 41: /api/settings/engines endpoint..." -ForegroundColor Cyan
    $enginesSettings = Invoke-RestMethod -Method Get -Uri "$base/api/settings/engines" -TimeoutSec 30 -ErrorAction Stop
    Assert-JsonProperty -Value $enginesSettings -PropertyName "total_engines" -Label "/api/settings/engines"
    Assert-JsonProperty -Value $enginesSettings -PropertyName "active_engines" -Label "/api/settings/engines"
    if ($enginesSettings.total_engines -le 0) {
        throw "[FAIL] /api/settings/engines expected total_engines > 0, got $($enginesSettings.total_engines)"
    }
    if ($enginesSettings.active_engines -le 0) {
        throw "[FAIL] /api/settings/engines expected active_engines > 0, got $($enginesSettings.active_engines)"
    }
    Write-Host "  [OK] /api/settings/engines returned $($enginesSettings.total_engines) engines ($($enginesSettings.active_engines) active)" -ForegroundColor Green
    Write-Host ""

    Write-Host "=====================================" -ForegroundColor Green
    Write-Host "[OK] All smoke tests PASSED" -ForegroundColor Green
    Write-Host "=====================================" -ForegroundColor Green
    exit 0
}
catch {
    Write-Host ""
    Write-Host "================================" -ForegroundColor Red
    Write-Host "[FAIL] Smoke test FAILED" -ForegroundColor Red
    Write-Host "================================" -ForegroundColor Red
    Write-Host ""
    Write-Host $_ -ForegroundColor Red
    exit 1
}
