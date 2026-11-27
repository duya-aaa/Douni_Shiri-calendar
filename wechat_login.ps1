param([switch]$AttemptLogin)

# 默认只读；仅 -AttemptLogin 且登录控件证据明确时，调用一次 InvokePattern。
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding = [Console]::OutputEncoding

function New-WechatLoginResult {
    param([string]$Status, [string]$ReasonCode, [string]$Detail,
          [string]$RecoveryStatus = 'not_attempted', [bool]$RequiresUserAction = $true)
    return [pscustomobject]@{
        status = $Status
        reason_code = $ReasonCode
        detail = $Detail
        recovery_status = $RecoveryStatus
        requires_user_action = $RequiresUserAction
    }
}

function Get-WechatViewKind {
    param([object[]]$Controls, [switch]$Hidden)
    # 只接受白名单控件的语义和类型，窗口标题或进程存在不能证明已登录。
    $inspectable = @($Controls | Where-Object { $_.Enabled -and ($Hidden -or -not $_.Offscreen) })
    $navigation = @($inspectable | Where-Object {
        $_.ControlType -in @('ControlType.Button', 'ControlType.TabItem')
    })
    $hasChat = @($navigation | Where-Object Name -eq '聊天').Count -gt 0
    $hasContacts = @($navigation | Where-Object Name -eq '通讯录').Count -gt 0
    $hasSearch = @($inspectable | Where-Object {
        $_.Name -eq '搜索' -and $_.ControlType -eq 'ControlType.Edit'
    }).Count -gt 0
    $online = $hasChat -and $hasContacts -and $hasSearch
    $loginButtons = @($inspectable | Where-Object {
        $_.Name -in @('进入微信', '登录') -and $_.ControlType -eq 'ControlType.Button'
    })
    $loginInstruction = @($inspectable | Where-Object {
        $_.Name -in @('扫码登录', '请在手机上确认登录', '用微信扫一扫二维码', '请使用手机微信扫码登录') -and
        $_.ControlType -eq 'ControlType.Text'
    }).Count -gt 0
    $loginContext = $loginInstruction -or @($inspectable | Where-Object {
        $_.Name -in @('切换账号', '切换帐号') -and $_.ControlType -eq 'ControlType.Button'
    }).Count -gt 0
    $enterWechat = @($loginButtons | Where-Object Name -eq '进入微信').Count -gt 0
    if ($Hidden) {
        # 隐藏窗口只提供明确的离线证据，不能用来确认主界面或触发登录动作。
        if ($loginInstruction -or $enterWechat -or ($loginContext -and $loginButtons.Count -gt 0)) { return 'manual_login' }
        return 'window_unavailable'
    }
    if ($online -and ($loginContext -or $loginButtons.Count -gt 0)) { return 'ambiguous' }
    if ($online) { return 'online' }
    if ($loginContext -and $loginButtons.Count -gt 0) { return 'login_button' }
    if ($loginContext -or $enterWechat) { return 'manual_login' }
    return 'unknown'
}

function Test-WechatInputDesktop {
    if (-not ('WechatLoginDesktop' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class WechatLoginDesktop {
    [DllImport("user32.dll", SetLastError=true)]
    public static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern bool GetUserObjectInformation(IntPtr handle, int index,
        StringBuilder buffer, uint length, out uint needed);
    [DllImport("user32.dll")]
    public static extern bool CloseDesktop(IntPtr handle);
    [DllImport("user32.dll")]
    public static extern bool IsWindowVisible(IntPtr handle);
    [DllImport("user32.dll")]
    public static extern bool IsIconic(IntPtr handle);
}
'@
    }
    $desktop = [WechatLoginDesktop]::OpenInputDesktop(0, $false, 1)
    if ($desktop -eq [IntPtr]::Zero) { return $false }
    try {
        $name = New-Object System.Text.StringBuilder 256
        [uint32]$needed = 0
        $ok = [WechatLoginDesktop]::GetUserObjectInformation($desktop, 2, $name, 512, [ref]$needed)
        return $ok -and $name.ToString() -eq 'Default'
    } finally {
        [void][WechatLoginDesktop]::CloseDesktop($desktop)
    }
}

function Test-WechatWindowVisible {
    param([IntPtr]$Handle)
    # 某些 Qt 隐藏窗口仍报告 IsOffscreen=false，必须另查 Win32 可见性。
    return $Handle -ne [IntPtr]::Zero -and [WechatLoginDesktop]::IsWindowVisible($Handle) -and
        -not [WechatLoginDesktop]::IsIconic($Handle)
}

function Test-WechatWindowIdentity {
    param([int]$ProcessId, [int[]]$ProcessIds, [long]$WindowHandle,
          [long[]]$MainWindowHandles, [string]$Title, [string]$ClassName)
    # 主窗口标题会变化；同一微信进程的主句柄可作为候选窗口，不能作为在线证据。
    return $ProcessIds -contains $ProcessId -and $ClassName -match '^Qt\d+QWindowIcon$' -and
        ($Title -in @('微信', 'Weixin') -or
         ($WindowHandle -ne 0 -and $MainWindowHandles -contains $WindowHandle))
}

function Get-WechatLoginSnapshot {
    $processes = @(Get-Process Weixin -ErrorAction SilentlyContinue)
    if ($processes.Count -eq 0) {
        return @{ Kind = 'process_missing'; Controls = @(); LoginButtons = @() }
    }
    if (-not (Test-WechatInputDesktop)) {
        return @{ Kind = 'desktop_unavailable'; Controls = @(); LoginButtons = @() }
    }
    Add-Type -AssemblyName UIAutomationClient
    Add-Type -AssemblyName UIAutomationTypes
    $processIds = @($processes | Select-Object -ExpandProperty Id)
    $mainHandles = @($processes | ForEach-Object { $_.MainWindowHandle.ToInt64() } | Where-Object { $_ -ne 0 })
    $windows = [System.Windows.Automation.AutomationElement]::RootElement.FindAll(
        [System.Windows.Automation.TreeScope]::Children,
        [System.Windows.Automation.Condition]::TrueCondition)
    $names = @('聊天', '通讯录', '搜索', '进入微信', '登录', '切换账号', '切换帐号',
               '扫码登录', '请在手机上确认登录', '用微信扫一扫二维码', '请使用手机微信扫码登录')
    # 仅查询白名单控件，应用代码不读取普通会话元素的名称或内容。
    $conditions = [System.Windows.Automation.Condition[]]@(foreach ($name in $names) {
        [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty, $name)
    })
    $knownControls = [System.Windows.Automation.OrCondition]::new($conditions)
    $views = @()
    foreach ($window in $windows) {
        if ($window.Current.ProcessId -notin $processIds) { continue }
        $candidate = Test-WechatWindowIdentity -ProcessId $window.Current.ProcessId -ProcessIds $processIds `
            -WindowHandle $window.Current.NativeWindowHandle -MainWindowHandles $mainHandles `
            -Title $window.Current.Name -ClassName $window.Current.ClassName
        if (-not $candidate) { continue }
        $visible = -not $window.Current.IsOffscreen -and $window.Current.IsEnabled -and
            (Test-WechatWindowVisible ([IntPtr]$window.Current.NativeWindowHandle))
        $elements = $window.FindAll([System.Windows.Automation.TreeScope]::Descendants,
                                   $knownControls)
        $controls = @()
        $loginButtons = @()
        foreach ($element in $elements) {
            if ($element.Current.ProcessId -ne $window.Current.ProcessId) { continue }
            $name = $element.Current.Name
            if ($name -notin $names) { continue }
            $control = [pscustomobject]@{
                Name = $name
                ControlType = $element.Current.ControlType.ProgrammaticName
                Enabled = $element.Current.IsEnabled
                Offscreen = $element.Current.IsOffscreen
            }
            $controls += $control
            if ($visible -and $name -in @('进入微信', '登录') -and $control.ControlType -eq 'ControlType.Button' -and
                $control.Enabled -and -not $control.Offscreen) {
                $pattern = $null
                if ($element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)) {
                    $loginButtons += @{ Element = $element; Pattern = $pattern; ProcessId = $window.Current.ProcessId; WindowHandle = $window.Current.NativeWindowHandle }
                }
            }
        }
        $kind = Get-WechatViewKind $controls -Hidden:(-not $visible)
        if ($kind -ne 'window_unavailable') {
            $views += @{ Kind = $kind; Controls = $controls; LoginButtons = $loginButtons }
        }
    }
    $snapshot = Select-WechatLoginView $views
    $snapshot.ProcessIds = $processIds
    return $snapshot
}

function Select-WechatLoginView {
    param([object[]]$Views)
    # 没有可检查的窗口与窗口存在但未提供控件是不同原因，不能混为不支持。
    if (-not $Views -or $Views.Count -eq 0) {
        return @{ Kind = 'window_unavailable'; Controls = @(); LoginButtons = @() }
    }
    $online = @($Views | Where-Object { $_.Kind -eq 'online' })
    $login = @($views | Where-Object { $_.Kind -in @('login_button', 'manual_login') })
    if (($online.Count -gt 0 -and $login.Count -gt 0) -or
        @($views | Where-Object { $_.Kind -eq 'ambiguous' }).Count -gt 0) {
        return @{ Kind = 'ambiguous'; Controls = @(); LoginButtons = @() }
    }
    if ($online.Count -gt 0) { return $online[0] }
    if ($login.Count -gt 0) { return $login[0] }
    return @{ Kind = 'unknown'; Controls = @(); LoginButtons = @() }
}

function Wait-WechatLoginSnapshot {
    # 登录是异步过程；短暂过渡页不能立即判定需要手机确认。最多六轮，每轮间隔半秒；外层进程超时仍为15秒。
    $snapshot = @{ Kind = 'unknown'; Controls = @(); LoginButtons = @() }
    for ($index = 0; $index -lt 6; $index++) {
        if (-not (Test-WechatInputDesktop)) {
            return @{ Kind = 'desktop_unavailable'; Controls = @(); LoginButtons = @() }
        }
        Start-Sleep -Milliseconds 500
        $snapshot = Get-WechatLoginSnapshot
        if ($snapshot.Kind -in @('online', 'manual_login', 'process_missing', 'desktop_unavailable')) {
            return $snapshot
        }
    }
    return $snapshot
}

function Get-WechatTrayWindowResult {
    param([int[]]$ProcessIds, [string]$Detail)
    # 只返回三态网络信号；地址和拥有连接的进程号留在本次探针内。
    $connections = $null
    try { $connections = @(Get-NetTCPConnection -ErrorAction Stop) } catch { }
    $present = @(Get-Process -Name Weixin -ErrorAction SilentlyContinue |
        Where-Object { $_.Id -in $ProcessIds } | Select-Object -ExpandProperty Id)
    if ($present.Count -eq 0) {
        return New-WechatLoginResult 'offline' 'process_missing' '微信客户端未运行；启动后仍需检查登录。'
    }
    $network = 'unknown'
    if ($null -ne $connections) {
        $network = 'disconnected'
        foreach ($connection in $connections) {
            if ($connection.State -ne 'Established' -or $connection.OwningProcess -notin $present) { continue }
            $remote = $null
            if (-not [System.Net.IPAddress]::TryParse($connection.RemoteAddress, [ref]$remote)) { continue }
            if ($remote.IsIPv4MappedToIPv6) { $remote = $remote.MapToIPv4() }
            if ([System.Net.IPAddress]::IsLoopback($remote) -or $remote.Equals([System.Net.IPAddress]::Any) -or
                $remote.Equals([System.Net.IPAddress]::IPv6Any)) { continue }
            $network = 'established'
            break
        }
    }
    $result = New-WechatLoginResult 'unknown' 'window_unavailable' $Detail 'probe_unavailable' $false
    Add-Member -InputObject $result -NotePropertyName process_running -NotePropertyValue $true
    Add-Member -InputObject $result -NotePropertyName tray_network_status -NotePropertyValue $network
    return $result
}

function Invoke-WechatLoginProbe {
    param([switch]$AllowAttempt)
    try {
        $snapshot = Get-WechatLoginSnapshot
        if ($snapshot.Kind -eq 'online') {
            return New-WechatLoginResult 'online' 'main_view_confirmed' '微信聊天、通讯录和搜索控件已确认。' 'not_attempted' $false
        }
        if ($snapshot.Kind -eq 'process_missing') {
            return New-WechatLoginResult 'offline' 'process_missing' '微信客户端未运行；启动后仍需检查登录。'
        }
        if ($snapshot.Kind -eq 'desktop_unavailable') {
            return New-WechatLoginResult 'unknown' 'desktop_unavailable' '交互桌面不可访问或已锁屏，本次登录检测不可用，无法判断已登录或未登录。' 'probe_unavailable' $false
        }
        if ($snapshot.Kind -eq 'window_unavailable') {
            return Get-WechatTrayWindowResult $snapshot.ProcessIds '当前没有可检查的微信窗口，可能隐藏至托盘、最小化或不在当前桌面；无法从界面确认登录状态。'
        }
        if ($snapshot.Kind -in @('unknown', 'ambiguous')) {
            return New-WechatLoginResult 'unknown' 'login_controls_unavailable' '当前客户端未提供可识别的登录控件，检测能力不足，无法确认登录状态。' 'probe_unavailable' $false
        }
        if (-not $AllowAttempt) {
            return New-WechatLoginResult 'offline' 'login_view_detected' '检测到微信登录界面；当前仅检查，请手动进入微信或完成手机确认。'
        }
        if ($snapshot.Kind -ne 'login_button' -or $snapshot.LoginButtons.Count -ne 1) {
            return New-WechatLoginResult 'offline' 'manual_confirmation_required' '需扫码或手机确认，未找到唯一可调用的登录按钮；请手动登录。' 'manual_login_required'
        }
        # 点击前再次检查桌面及明确主界面证据，避免状态变化后误操作。
        if (-not (Test-WechatInputDesktop)) {
            return New-WechatLoginResult 'unknown' 'desktop_unavailable' '交互桌面不可访问，本次登录检测不可用，未执行登录操作。' 'probe_unavailable' $false
        }
        $confirmed = Get-WechatLoginSnapshot
        if ($confirmed.Kind -eq 'online') {
            return New-WechatLoginResult 'online' 'main_view_confirmed' '微信已显示主界面，无需重新登录。' 'not_attempted' $false
        }
        if ($confirmed.Kind -ne 'login_button' -or $confirmed.LoginButtons.Count -ne 1) {
            return New-WechatLoginResult 'unknown' 'login_view_changed' '客户端视图已变化，本次检测无法确认登录状态，未执行点击。' 'probe_unavailable' $false
        }
        $target = $confirmed.LoginButtons[0]
        if (-not (Test-WechatWindowVisible ([IntPtr]$target.WindowHandle)) -or
            $target.Element.Current.ProcessId -ne $target.ProcessId -or
            $target.Element.Current.Name -notin @('进入微信', '登录') -or
            $target.Element.Current.ControlType -ne [System.Windows.Automation.ControlType]::Button -or
            -not $target.Element.Current.IsEnabled -or $target.Element.Current.IsOffscreen) {
            return New-WechatLoginResult 'unknown' 'login_target_changed' '客户端控件已变化，本次检测无法确认登录状态，未执行点击。' 'probe_unavailable' $false
        }
        $target.Pattern.Invoke()
        $after = Wait-WechatLoginSnapshot
        if ($after.Kind -eq 'online') {
            return New-WechatLoginResult 'online' 'main_view_confirmed' '已尝试进入微信，并确认主界面。' 'login_attempted' $false
        }
        if ($after.Kind -eq 'window_unavailable') {
            return Get-WechatTrayWindowResult $after.ProcessIds '已尝试一次进入微信，后续窗口不可检查，无法从界面确认登录状态。'
        }
        if ($after.Kind -eq 'desktop_unavailable') {
            return New-WechatLoginResult 'unknown' $after.Kind '已尝试一次进入微信，后续桌面或窗口不可检查，无法确认登录状态。' 'probe_unavailable' $false
        }
        if ($after.Kind -notin @('login_button', 'manual_login', 'process_missing')) {
            return New-WechatLoginResult 'unknown' 'login_controls_unavailable' '已尝试一次进入微信，后续控件无法识别，当前检测不能确认登录状态。' 'probe_unavailable' $false
        }
        $status = if ($after.Kind -in @('login_button', 'manual_login', 'process_missing')) { 'offline' } else { 'unknown' }
        return New-WechatLoginResult $status 'manual_confirmation_required' '已尝试一次进入微信，尚未确认登录；请完成手机确认或手动登录。' 'manual_login_required'
    } catch {
        # 不输出异常原文、窗口内容或账号信息。
        return New-WechatLoginResult 'unknown' 'login_probe_failed' '登录检测接口不可用，无法确认微信状态，请检查探针运行环境和客户端兼容性。' 'probe_unavailable' $false
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    Invoke-WechatLoginProbe -AllowAttempt:$AttemptLogin | ConvertTo-Json -Compress
}
