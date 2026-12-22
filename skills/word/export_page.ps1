<#
.SYNOPSIS
在独立的桌面 Word 实例中只读打开已检查的 .docx，导出指定页并退出。
.PARAMETER Source
源文档的绝对路径。
.PARAMETER Pdf
临时目录内的单页 PDF 路径。
.PARAMETER Page
从 1 开始的目标页码。
#>
param([string]$Source, [string]$Pdf, [int]$Page)

$ErrorActionPreference = 'Stop'
try {
    $word = New-Object -ComObject Word.Application
} catch {
    throw '无法启动桌面 Word，请检查是否已安装且当前环境允许使用 Word COM。'
}

try {
    # 仅使用新创建的实例，禁用宏，关闭打开和打印阶段的自动更新。
    $word.AutomationSecurity = 3  # msoAutomationSecurityForceDisable
    $word.DisplayAlerts = 0
    $options = $word.Options
    $linksAtOpen = $options.UpdateLinksAtOpen
    $linksAtPrint = $options.UpdateLinksAtPrint
    $fieldsAtPrint = $options.UpdateFieldsAtPrint
    try {
        $options.UpdateLinksAtOpen = $false
        $options.UpdateLinksAtPrint = $false
        $options.UpdateFieldsAtPrint = $false

        # 禁止转换提示，只读打开且不加入最近文件。17 表示 PDF，3 表示指定起止页。
        $doc = $word.Documents.Open($Source, $false, $true, $false)
        $pages = $doc.ComputeStatistics(2)  # wdStatisticPages
        if ($Page -gt $pages) { throw "文档共 $pages 页，无法导出第 $Page 页。" }
        $doc.ExportAsFixedFormat($Pdf, 17, $false, 0, 3, $Page, $Page)
    } finally {
        $options.UpdateLinksAtOpen = $linksAtOpen
        $options.UpdateLinksAtPrint = $linksAtPrint
        $options.UpdateFieldsAtPrint = $fieldsAtPrint
    }
} finally {
    $word.Quit(0)  # wdDoNotSaveChanges
}
