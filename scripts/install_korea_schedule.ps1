# 한국 PC 의 Windows 작업 스케줄러가 매일 아침 수집을 직접 시작하게 한다 (Windows 10/11).
#
# 왜: GitHub 의 무료 예약 실행(cron)은 몇 시간씩 늦게 시작한다 (12/11 18:15, 12/12 18:39 에 시작한 날도 있음).
#     이 PC 가 매일 05:40 에 GitHub 에 "지금 시작" 을 보내면 바로 시작한다.
#     05:40 한국 PC 수집(korea.yml) → 끝나면 매일 메일(daily.yml) → 06:10 안팎 메일 도착.
#     PC 가 꺼진 날은 GitHub 예약(03:17·04:57·06:17)이 예전처럼 대신한다 (늦을 수 있음).
#
# 준비: GitHub 토큰 (한 번만)
#   github.com → 오른쪽 위 사진 → Settings → Developer settings → Personal access tokens → Fine-grained tokens
#   → Generate new token
#      Token name: kyeongbuk-korea-pc,  Expiration: 1 year (만료 전에 새로 받아 이 스크립트를 다시 실행)
#      Repository access: Only select repositories → thskal17-sudo/kyeongbuk
#      Permissions → Repository permissions → Actions: Read and write   (다른 권한은 주지 않음)
#   → Generate token → github_pat_... 로 시작하는 값을 복사
#
# 실행 (PowerShell 을 '관리자 권한으로 실행' 해서)
#   Set-ExecutionPolicy -Scope Process Bypass
#   .\install_korea_schedule.ps1                 # 토큰을 물어봄 (화면에 보이지 않게 입력)
#   .\install_korea_schedule.ps1 -Time 05:20     # 시작 시각 바꾸기
#   .\install_korea_schedule.ps1 -Test           # 설치 뒤 지금 한 번 시작해 보기
#   .\install_korea_schedule.ps1 -Remove         # 작업 지우기
#
# 토큰은 C:\ProgramData\kyeongbuk\token.bin 에 이 PC 전용 암호화(DPAPI)로 저장하고, 관리자·SYSTEM 만 읽게 한다.
param(
    [string]$Time = "05:40",
    [string]$Repo = "thskal17-sudo/kyeongbuk",
    [switch]$Test,
    [switch]$Remove
)
$ErrorActionPreference = "Stop"
$TaskName = "kyeongbuk-daily-kick"
$Dir = "C:\ProgramData\kyeongbuk"

function Fail($msg) { Write-Host "`n[중단] $msg" -ForegroundColor Red; exit 1 }

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Fail "PowerShell 을 '관리자 권한으로 실행' 한 뒤 다시 실행하세요." }

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Remove-Item "$Dir\token.bin", "$Dir\kick.ps1" -ErrorAction SilentlyContinue
    Write-Host "작업과 토큰을 지웠습니다. GitHub 예약만으로 돌아갑니다."
    exit 0
}

New-Item -ItemType Directory -Force -Path $Dir | Out-Null
# 관리자·SYSTEM 만 읽고 쓰게 (상속 끊음)
icacls $Dir /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" /Q | Out-Null

# 1. 토큰 저장 (이미 있으면 Enter 로 그대로 둠)
Add-Type -AssemblyName System.Security
$tokenFile = "$Dir\token.bin"
$prompt = if (Test-Path $tokenFile) { "GitHub 토큰 (그대로 두려면 Enter)" } else { "GitHub 토큰 (github_pat_...)" }
$sec = Read-Host $prompt -AsSecureString
$plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
if ($plain) {
    $plain = $plain.Trim()
    # 토큰이 맞는지 확인: 저장소의 korea.yml 작업을 읽어 본다
    $h = @{ Authorization = "Bearer $plain"; Accept = "application/vnd.github+json"; "X-GitHub-Api-Version" = "2022-11-28" }
    try {
        Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/actions/workflows/korea.yml" -Headers $h | Out-Null
    } catch {
        Fail "토큰으로 저장소를 읽지 못했습니다. 저장소 선택(thskal17-sudo/kyeongbuk)과 Actions: Read and write 권한을 확인하세요. ($($_.Exception.Message))"
    }
    $bytes = [Security.Cryptography.ProtectedData]::Protect([Text.Encoding]::UTF8.GetBytes($plain), $null, "LocalMachine")
    [IO.File]::WriteAllBytes($tokenFile, $bytes)
    Write-Host "토큰 확인·저장함: $tokenFile"
} elseif (-not (Test-Path $tokenFile)) {
    Fail "토큰이 없습니다. 위 '준비' 대로 토큰을 만들어 넣어 주세요."
}

# 2. 매일 실행할 스크립트 (영문만: Windows PowerShell 5.1 이 BOM 없는 파일의 한글을 깨뜨림)
$kick = @"
`$ErrorActionPreference = 'Stop'
`$log = '$Dir\kick.log'
function Log(`$m) { Add-Content -Path `$log -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + `$m) }
Add-Type -AssemblyName System.Security
try {
    `$tok = [Text.Encoding]::UTF8.GetString([Security.Cryptography.ProtectedData]::Unprotect([IO.File]::ReadAllBytes('$tokenFile'), `$null, 'LocalMachine'))
} catch { Log ('token read failed: ' + `$_.Exception.Message); exit 1 }
`$h = @{ Authorization = "Bearer `$tok"; Accept = 'application/vnd.github+json'; 'X-GitHub-Api-Version' = '2022-11-28' }
`$body = '{"ref":"main","inputs":{"kick_daily":"true"}}'
for (`$i = 1; `$i -le 6; `$i++) {
    try {
        Invoke-RestMethod -Method Post -Uri 'https://api.github.com/repos/$Repo/actions/workflows/korea.yml/dispatches' -Headers `$h -Body `$body -ContentType 'application/json' | Out-Null
        Log 'started korea.yml (kick_daily=true)'
        exit 0
    } catch {
        Log ("try `$i failed: " + `$_.Exception.Message)
        Start-Sleep -Seconds (60 * `$i)   # network may not be up right after boot/wake
    }
}
exit 1
"@
Set-Content -Path "$Dir\kick.ps1" -Value $kick -Encoding ASCII

# 3. 작업 스케줄러 등록: 매일 $Time, SYSTEM 계정 (로그인하지 않아도 실행),
#    그 시각에 PC 가 꺼져 있었으면 켜진 뒤 바로 실행, 절전 중이면 깨워서 실행
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Dir\kick.ps1`""
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "kyeongbuk: start korea.yml then daily.yml every morning (GitHub cron is late)" -Force | Out-Null
Write-Host "작업 스케줄러에 등록함: '$TaskName' 매일 $Time"

# 4. 실행기 서비스가 켜져 있는지 확인 (korea.yml 은 이 PC 의 실행기가 돌린다)
$svc = Get-Service -Name "actions.runner.*" -ErrorAction SilentlyContinue | Select-Object -First 1
if ($svc) { Write-Host "GitHub 실행기 서비스: $($svc.Name) ($($svc.Status))" }
else { Write-Host "[주의] GitHub 실행기 서비스를 찾지 못했습니다. install_korea_runner.ps1 로 먼저 설치하세요." -ForegroundColor Yellow }

if ($Test) {
    Start-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 8
    Write-Host "지금 한 번 시작했습니다. 기록:"
    Get-Content "$Dir\kick.log" -Tail 3 -ErrorAction SilentlyContinue
    Write-Host "GitHub 저장소 Actions 탭에서 '한국 PC 수집' 이 시작되고, 끝나면 '매일 강사 공고 수집·메일 발송' 이 이어지는지 보세요."
}
