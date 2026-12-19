$ErrorActionPreference = 'Stop'
$integrationRoot = $PSScriptRoot
$runtimeRoot = Join-Path $integrationRoot '.cache'
New-Item -ItemType Directory -Force "$runtimeRoot/home", "$runtimeRoot/tmp" | Out-Null
$previousMavenOpts = $env:MAVEN_OPTS
$previousTemp = $env:TEMP
$previousTmp = $env:TMP
try {
    $env:TEMP = "$runtimeRoot/tmp"
    $env:TMP = $env:TEMP
    $env:MAVEN_OPTS = "$previousMavenOpts -Duser.home=`"$runtimeRoot/home`" -Djava.io.tmpdir=`"$runtimeRoot/tmp`""
    & mvn "-f" "$integrationRoot/pom.xml" "-Dmaven.repo.local=$runtimeRoot/m2" -B test
    if ($LASTEXITCODE -ne 0) { throw "Spring 集成测试失败，退出码 $LASTEXITCODE" }
} finally {
    $env:MAVEN_OPTS = $previousMavenOpts
    $env:TEMP = $previousTemp
    $env:TMP = $previousTmp
}
