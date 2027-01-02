function Install-TeleChant {
    [CmdletBinding()]
    param()
    $ErrorActionPreference = 'Stop'
    $oldProgress = $ProgressPreference
    $ProgressPreference = 'SilentlyContinue'
    $temp = $null
    $statusFile = $null
    $oldStatus = $env:TELECHANT_INSTALL_STATUS
    $oldUvScript = $env:TELECHANT_UV_SCRIPT
    $exitCode = 1
    $failure = 'Could not prepare the installer. Check your temporary folder permissions, then try again.'
    try {
        $arch = $env:PROCESSOR_ARCHITEW6432
        if (!$arch) { $arch = $env:PROCESSOR_ARCHITECTURE }
        if ($env:OS -ne 'Windows_NT' -or $arch -notin 'AMD64', 'ARM64') {
            $failure = 'TeleChant requires Windows on x86-64 or ARM64. Run this command on a supported system.'
            throw $failure
        }

        $installer = $env:TELECHANT_INSTALLER
        if (Test-Path Env:TELECHANT_INSTALLER) {
            if ($installer -notmatch '^(?:[A-Za-z]:[\\/]|\\\\[^\\]+\\[^\\]+\\)' -or
                !(Test-Path -LiteralPath $installer -PathType Leaf)) {
                $failure = 'TELECHANT_INSTALLER must be an existing absolute file path. Correct it, then try again.'
                throw $failure
            }
        }

        $destination = $env:TELECHANT_HOME
        if (!$destination) { $destination = Join-Path $env:USERPROFILE 'TeleChant' }
        Write-Host (@(
            "TeleChant will install uv if needed, Python 3.13, and TeleChant in $destination."
            'comfy-cli 1.33.0'
            'Source https://pypi.org/project/comfy-cli/1.33.0/'
            'GPLv3 https://github.com/Comfy-Org/comfy-cli/blob/v1.33.0/LICENSE'
        ) -join [Environment]::NewLine)
        $temp = Join-Path ([IO.Path]::GetTempPath()) ([Guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $temp | Out-Null

        function Find-Uv {
            $absolute = '^(?:[A-Za-z]:[\\/]|\\\\[^\\]+\\[^\\]+(?:\\|$))'
            $activeRoots = foreach ($root in $env:VIRTUAL_ENV, $env:CONDA_PREFIX) {
                if ($root -match $absolute) {
                    [IO.Path]::GetFullPath($root).TrimEnd('\') + '\'
                }
            }
            $directories = ($env:Path -split ';') + @(
                "$env:USERPROFILE\.local\bin", "$env:USERPROFILE\.cargo\bin"
            )
            :search foreach ($directory in $directories) {
                if ($directory -match $absolute) {
                    $full = [IO.Path]::GetFullPath($directory).TrimEnd('\') + '\'
                    foreach ($root in $activeRoots) {
                        if ($full.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { continue search }
                    }
                    $candidate = Join-Path $directory 'uv.exe'
                    if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
                }
            }
        }

        $uv = Find-Uv
        if (!$uv) {
            $uvScript = Join-Path $temp 'uv.ps1'
            $failure = 'Could not download uv from astral.sh. Check your connection, then run the same command again.'
            Invoke-WebRequest -UseBasicParsing 'https://astral.sh/uv/0.14.0/install.ps1' -OutFile $uvScript -TimeoutSec 60
            $failure = 'Could not install uv. Install uv from astral.sh, then run the same command again.'
            $env:TELECHANT_UV_SCRIPT = $uvScript
            $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
            & $powershell -NoProfile -NonInteractive -Command '
                try {
                    $env:UV_INSTALL_DIR = Join-Path $env:USERPROFILE ''.local\bin''
                    $env:UV_UNMANAGED_INSTALL = $null
                    $env:UV_NO_MODIFY_PATH = ''1''
                    & ([ScriptBlock]::Create([IO.File]::ReadAllText($env:TELECHANT_UV_SCRIPT)))
                } catch { exit 1 }
            ' *> $null
            if ($LASTEXITCODE -ne 0) { throw $failure }
            $uv = Find-Uv
            if (!$uv) { throw $failure }
        }

        if (!$installer) {
            $installer = Join-Path $temp 'install.py'
            $failure = 'Could not download the TeleChant installer from telechant.com. Check your connection, then run the same command again.'
            Invoke-WebRequest -UseBasicParsing 'https://telechant.com/install.py' -OutFile $installer -TimeoutSec 60
        }
        function Invoke-InstallerProcess($file, $arguments, [switch]$cleanUv, [switch]$capture) {
            $process = New-Object System.Diagnostics.Process
            try {
                $process.StartInfo.FileName = $file
                $process.StartInfo.Arguments = $arguments
                $process.StartInfo.UseShellExecute = $false
                $process.StartInfo.RedirectStandardInput = $true
                if ($capture) {
                    $process.StartInfo.RedirectStandardOutput = $true
                    $process.StartInfo.StandardOutputEncoding = [Text.Encoding]::UTF8
                }
                $environment = $process.StartInfo.EnvironmentVariables
                if ($cleanUv) {
                    $process.StartInfo.WorkingDirectory = $temp
                    foreach ($name in @($environment.Keys)) {
                        if (($name -like 'UV_*' -and $name -ne 'UV_CACHE_DIR') -or
                            $name -in 'VIRTUAL_ENV', 'CONDA_PREFIX', 'PYTHONHOME', 'PYTHONPATH') {
                            $environment.Remove($name)
                        }
                    }
                    # Variables, because uv before 0.8 rejects the matching options.
                    $environment['UV_PYTHON_PREFERENCE'] = 'only-managed'
                    $environment['UV_PYTHON_INSTALL_BIN'] = '0'
                    $environment['UV_PYTHON_INSTALL_REGISTRY'] = '0'
                } else {
                    $environment['UV'] = $uv
                }
                [void]$process.Start()
                $process.StandardInput.Close()
                $output = if ($capture) { $process.StandardOutput.ReadToEnd() }
                $process.WaitForExit()
                return @{ Code = $process.ExitCode; Output = $output }
            } finally {
                $process.Dispose()
            }
        }

        $failure = 'Could not install Python 3.13 with uv. Check your connection or update uv from astral.sh, then try again.'
        $result = Invoke-InstallerProcess $uv 'python install --no-config 3.13' -cleanUv
        if ($result.Code -ne 0) { $exitCode = $result.Code; throw $failure }

        $failure = 'Could not locate uv-managed Python 3.13. Update uv from astral.sh, then try again.'
        $result = Invoke-InstallerProcess $uv 'python find --no-config --no-project --system 3.13' -cleanUv -capture
        if ($result.Code -ne 0) { $exitCode = $result.Code; throw $failure }
        $python = $result.Output.Trim()
        if ($python -notmatch '^(?:[A-Za-z]:[\\/]|\\\\[^\\]+\\[^\\]+\\)' -or
            !(Test-Path -LiteralPath $python -PathType Leaf)) {
            throw $failure
        }

        $failure = 'Could not run the TeleChant installer with Python 3.13. Run the same command again.'
        $statusFile = Join-Path $temp 'explained'
        $env:TELECHANT_INSTALL_STATUS = $statusFile
        $result = Invoke-InstallerProcess $python ('-I "' + $installer + '"')
        if ($result.Code -ne 0) { $exitCode = $result.Code; throw $failure }
        $launcherDir = Join-Path $env:USERPROFILE '.local\bin'
        $pathEntries = ($env:Path -split ';') | ForEach-Object { $_.TrimEnd('\') }
        if ($pathEntries -notcontains $launcherDir -and
            (Test-Path -LiteralPath (Join-Path $launcherDir 'telechant.cmd') -PathType Leaf)) {
            $env:Path = if ($env:Path) { "$launcherDir;$env:Path" } else { $launcherDir }
        }
        $exitCode = 0
    } catch {
        if (!$statusFile -or !(Test-Path -LiteralPath $statusFile)) {
            [Console]::Error.WriteLine($failure)
        }
    } finally {
        $env:TELECHANT_INSTALL_STATUS = $oldStatus
        $env:TELECHANT_UV_SCRIPT = $oldUvScript
        $ProgressPreference = $oldProgress
        if ($temp) {
            Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue
        }
        $global:LASTEXITCODE = $exitCode
    }
    if ($exitCode -ne 0) {
        Write-Error $failure -ErrorAction SilentlyContinue
    }
}
Install-TeleChant
