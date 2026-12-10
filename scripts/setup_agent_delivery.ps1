param(
    [Parameter(Mandatory = $true)]
    [string]$OutputPath,
    [string]$GuiConfig
)

$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot 'runtime'
$executable = Join-Path $source 'ai-teaching-platform-mcp.exe'
if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) {
    throw '交付包缺少 MCP 运行时。'
}
if (Test-Path -LiteralPath $OutputPath) {
    throw '输出目录已存在，请选择新目录。'
}
$output = [IO.Path]::GetFullPath($OutputPath)
$plugin = Join-Path $output 'plugins/teaching-platform'
New-Item -ItemType Directory -Path $plugin -Force | Out-Null
Copy-Item -LiteralPath $source -Destination (Join-Path $plugin 'runtime') -Recurse
$meta = Join-Path $plugin '.codex-plugin'
New-Item -ItemType Directory -Path $meta -Force | Out-Null
$manifest = @{
    name = 'teaching-platform'
    version = '0.1.0'
    description = 'Agent 教学案例工具'
    requires_local_executor = $true
    mcpServers = './.mcp.json'
}
$dataDir = Join-Path $env:LOCALAPPDATA 'TeachingPlatformAgent'
$entry = @{
    command = (Join-Path $plugin 'runtime/ai-teaching-platform-mcp.exe')
    env = @{
        AI_TEACHING_PLATFORM_DB = (Join-Path $dataDir 'framework.sqlite3')
        AI_TEACHING_PLATFORM_LOCK = (Join-Path $dataDir 'framework.lock')
    }
}
if ($GuiConfig) {
    $entry.env['AI_TEACHING_PLATFORM_GUI_CONFIG'] = (Resolve-Path -LiteralPath $GuiConfig).Path
}
$manifest | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $meta 'plugin.json') -Encoding utf8
@{mcpServers = @{'teaching-platform' = $entry}} | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $plugin '.mcp.json') -Encoding utf8
$market = Join-Path $output '.agents/plugins'
New-Item -ItemType Directory -Path $market -Force | Out-Null
@{
    name = 'teaching-platform-local'
    plugins = @(@{
        name = 'teaching-platform'
        source = @{source = 'local'; path = './plugins/teaching-platform'}
        policy = @{installation = 'AVAILABLE'; authentication = 'ON_INSTALL'}
        category = 'Productivity'
    })
} | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $market 'marketplace.json') -Encoding utf8
@{mcpServers = @{'teaching-platform' = $entry}} | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $output 'generic.mcp.json') -Encoding utf8
$configs = Join-Path $output 'host-configs'
New-Item -ItemType Directory -Path $configs -Force | Out-Null
@{mcpServers = @{'teaching-platform' = $entry}} | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $configs 'antigravity.mcp.json') -Encoding utf8
$claudeEntry = @{type = 'stdio'; command = $entry.command; env = $entry.env}
@{mcpServers = @{'teaching-platform' = $claudeEntry}} | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $configs 'claude-code.mcp.json') -Encoding utf8
$dshConfig = @{serverName = 'teaching-platform'; transport = 'stdio'; command = $entry.command; env = $entry.env}
$dshJson = $dshConfig | ConvertTo-Json -Depth 8 -Compress
$dshText = "- insert:`n    - id: mcp-teaching-platform`n      name: '@deepseek-ai/dsh-mcp-client'`n      config: $dshJson`n"
[IO.File]::WriteAllText((Join-Path $configs 'deepseek-harness.patch.yml'), $dshText, [Text.UTF8Encoding]::new($false))
Write-Output "已生成宿主配置：$output"
