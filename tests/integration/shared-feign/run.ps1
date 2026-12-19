param([string]$Maven = 'mvn', [string]$CacheRoot = "$PSScriptRoot/.cache", [string]$MavenRepository = '')
$ErrorActionPreference = 'Stop'
$CacheRoot = [IO.Path]::GetFullPath($CacheRoot)
if (-not $MavenRepository) { $MavenRepository = "$CacheRoot/m2" }
New-Item -ItemType Directory -Force "$CacheRoot/home", "$CacheRoot/tmp", "$PSScriptRoot/consumer/.cache/tmp", "$PSScriptRoot/consumer/.cache/home" | Out-Null
$previousOptions = $env:MAVEN_OPTS
$previousTemp = $env:TEMP
$previousTmp = $env:TMP
try {
    $env:TEMP = "$CacheRoot/tmp"
    $env:TMP = $env:TEMP
    $env:MAVEN_OPTS = "$previousOptions -Duser.home=`"$CacheRoot/home`" -Djava.io.tmpdir=`"$CacheRoot/tmp`""
    & $Maven -f "$PSScriptRoot/pom.xml" "-Dmaven.repo.local=$MavenRepository" -B test
    if ($LASTEXITCODE -ne 0) { throw "共享Feign集成失败，退出码 $LASTEXITCODE" }
} finally {
    $env:MAVEN_OPTS = $previousOptions
    $env:TEMP = $previousTemp
    $env:TMP = $previousTmp
}
