"""Scripts prêts à l'emploi semés une fois dans la bibliothèque. L'administrateur peut ensuite les modifier ou les
supprimer : chacun n'est inséré qu'au premier démarrage qui le connaît (drapeau dans settings), jamais ré-imposé."""

# Installe/maj le dernier pilote NVIDIA (GeForce Game Ready, DCH) via l'API publique de NVIDIA, puis en silencieux.
# Écrit sans accent dans les sorties pour rester lisible quelle que soit la page de code du poste.
NVIDIA_WINDOWS = r'''# loco - Pilote NVIDIA : installe ou met a jour le dernier Game Ready (DCH) sur ce poste.
# Detecte le GPU, interroge l'API NVIDIA, compare a la version installee, telecharge et installe en silencieux.
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$gpu = Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue |
       Where-Object { $_.Name -match 'NVIDIA' } | Select-Object -First 1
if (-not $gpu) { Write-Output 'Aucun GPU NVIDIA sur ce poste : rien a faire.'; exit 0 }
Write-Output "GPU : $($gpu.Name)"

# Version installee au format NVIDIA (ex. 31.0.15.5186 -> 551.86)
$installed = '0.0'
if ($gpu.DriverVersion -match '(\d+)\.(\d+)\.(\d+)\.(\d+)$') {
    $d = ($Matches[3] + $Matches[4]) -replace '\D', ''
    if ($d.Length -ge 5) { $d = $d.Substring($d.Length - 5); $installed = $d.Substring(0, 3) + '.' + $d.Substring(3, 2) }
}
Write-Output "Pilote installe : $installed"

$notebook = [bool](Get-CimInstance Win32_Battery -ErrorAction SilentlyContinue)
$osId = if ([Environment]::OSVersion.Version.Build -ge 22000) { 135 } else { 57 }   # 135 = Windows 11, 57 = Windows 10 64-bit
$model = ($gpu.Name -replace '.*NVIDIA ', '').Trim()

function Lookup($t, $p) {
    $u = "https://www.nvidia.com/Download/API/lookupValueSearch.aspx?TypeID=$t&ParentID=$p"
    (Invoke-RestMethod -Uri $u -UseBasicParsing -TimeoutSec 60).LookupValueSearch.LookupValues.LookupValue
}

$gf = Lookup 1 0 | Where-Object { $_.Name -match 'GeForce' } | Select-Object -First 1
if (-not $gf) { Write-Output 'API NVIDIA : type GeForce introuvable.'; exit 1 }

$psid = $null; $pfid = $null; $fbSid = $null; $fbFid = $null
foreach ($s in (Lookup 2 $gf.Value)) {
    if (($s.Name -match 'Notebook') -ne $notebook) { continue }
    $prods = Lookup 3 $s.Value
    if (-not $fbSid -and $prods) { $fbSid = $s.Value; $fbFid = ($prods | Select-Object -First 1).Value }
    foreach ($pr in $prods) {
        $pn = ($pr.Name -replace 'NVIDIA ', '').Trim()
        if ($model -like "*$pn*" -or $pn -like "*$model*") { $psid = $s.Value; $pfid = $pr.Value; break }
    }
    if ($pfid) { break }
}
if (-not $pfid) { $psid = $fbSid; $pfid = $fbFid }   # GPU non identifie finement : le paquet bureau/portable NVIDIA est universel
if (-not $pfid) { Write-Output 'API NVIDIA : serie ou produit introuvable.'; exit 1 }

$api = "https://gfwsl.geforce.com/services_toolkit/services/com/nvidia/services/AjaxDriverService.php" +
       "?func=DriverManualLookup&psid=$psid&pfid=$pfid&osID=$osId&languageCode=1033&isWHQL=1&dch=1&sort1=0&numberOfResults=1"
$r = Invoke-RestMethod -Uri $api -UseBasicParsing -TimeoutSec 60
if (-not $r.IDS) { Write-Output 'API NVIDIA : aucun pilote DCH pour ce GPU et cette version de Windows.'; exit 1 }
$latest = [string]$r.IDS[0].downloadInfo.Version
$dl = [string]$r.IDS[0].downloadInfo.DownloadURL
Write-Output "Dernier pilote NVIDIA : $latest"

if ([version]$installed -ge [version]$latest) { Write-Output 'Deja a jour.'; exit 0 }

$tmp = Join-Path $env:TEMP "nvidia-$latest.exe"
Write-Output "Telechargement : $dl"
Invoke-WebRequest -Uri $dl -OutFile $tmp -UseBasicParsing -TimeoutSec 1800
Write-Output 'Installation silencieuse (-s -noreboot -clean)...'
$proc = Start-Process -FilePath $tmp -ArgumentList '-s -noreboot -clean' -Wait -PassThru
Remove-Item $tmp -Force -ErrorAction SilentlyContinue
if ($proc.ExitCode -le 1) { Write-Output "Pilote NVIDIA $latest installe (code $($proc.ExitCode))." }
else { Write-Output "Installeur NVIDIA : echec, code $($proc.ExitCode)."; exit $proc.ExitCode }
'''

# Répare les fichiers système de Windows : DISM /RestoreHealth (répare l'image) puis SFC /scannow (fichiers système).
REPAIR_WINDOWS = r'''# loco - Reparation de Windows : DISM /RestoreHealth puis SFC /scannow.
$ErrorActionPreference = 'Continue'

Write-Output '=== DISM /Online /Cleanup-Image /RestoreHealth ==='
$dism = & DISM.exe /Online /Cleanup-Image /RestoreHealth 2>&1 | Out-String
$dismCode = $LASTEXITCODE
# On retire les lignes de progression (« [====   12.3% ] ») pour ne garder que l'essentiel.
($dism -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch '^\[' } | Select-Object -Last 10) |
    ForEach-Object { Write-Output $_.Trim() }
Write-Output "DISM : code $dismCode"

Write-Output ''
Write-Output '=== SFC /scannow ==='
# SFC ecrit en UTF-16 : on retire les octets nuls et les lignes de progression.
$sfc = (& "$env:SystemRoot\System32\sfc.exe" /scannow 2>&1 | Out-String) -replace "`0", ''
$sfcCode = $LASTEXITCODE
($sfc -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch 'Verification \d+%' }) |
    ForEach-Object { Write-Output $_.Trim() }
Write-Output "SFC : code $sfcCode"

if ($dismCode -ne 0 -or $sfcCode -ne 0) { exit 1 } else { exit 0 }
'''

# Nettoie les fichiers temporaires (dossiers Temp, cache de Windows Update) et vide la corbeille ; indique l'espace libéré.
CLEAN_TEMP_WINDOWS = r'''# loco - Nettoyage des fichiers temporaires de Windows.
$ErrorActionPreference = 'Continue'

function FolderSize($p) {
    if (Test-Path $p) { [long]((Get-ChildItem $p -Recurse -Force -ErrorAction SilentlyContinue |
        Measure-Object -Property Length -Sum).Sum) } else { 0 }
}

$targets = @("$env:SystemRoot\Temp", "$env:TEMP", "$env:SystemRoot\SoftwareDistribution\Download")
$before = 0; foreach ($t in $targets) { $before += FolderSize $t }

foreach ($t in $targets) {
    if (Test-Path $t) {
        Get-ChildItem $t -Force -ErrorAction SilentlyContinue |
            ForEach-Object { Remove-Item $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }
        Write-Output "Nettoye : $t"
    }
}
try { Clear-RecycleBin -Force -ErrorAction SilentlyContinue; Write-Output 'Corbeille videe.' } catch { }

$after = 0; foreach ($t in $targets) { $after += FolderSize $t }
$freed = [math]::Round(($before - $after) / 1MB, 1)
Write-Output "Espace libere : $freed Mo."
'''

# Libère Windows Installer quand une installation l'occupe (toutes les installations MSI échouent en 1618, y compris la
# mise à jour de l'agent) : même règle que l'agent, ce qui l'occupe est arrêté tout de suite (Windows annule proprement
# l'installation arrêtée) ; en dernier recours, le service Windows Installer est arrêté (il redémarre à la demande).
# Sorties sans accent (page de code du poste).
UNBLOCK_MSI_WINDOWS = r'''# loco - Liberer Windows Installer : arrete l'installation qui l'occupe (erreur 1618 en boucle).
$ErrorActionPreference = 'Continue'

function Open {
    # Installations en cours : msiexec hors service au repos, dont les serveurs d'actions (-Embedding).
    Get-CimInstance Win32_Process -Filter "Name='msiexec.exe'" |
        Where-Object { -not ($_.CommandLine -match '/V' -and $_.CommandLine.Length -lt 40) -and $_.CommandLine -notmatch 'loco-client' }
}
function Held {
    try { $m = [System.Threading.Mutex]::OpenExisting('Global\_MSIExecute'); if ($m.WaitOne(0)) { $m.ReleaseMutex(); $false } else { $true } } catch { $false }
}

$open = @(Open)
if ($open.Count -eq 0 -and -not (Held)) {
    Write-Output 'Windows Installer est libre : aucune installation en cours.'
} else {
    foreach ($p in $open) {
        $age = [int]((Get-Date) - $p.CreationDate).TotalMinutes
        $line = ($p.CommandLine -replace '\s+', ' ')
        if ($line.Length -gt 120) { $line = $line.Substring(0, 120) }
        Write-Output ("Arretee (depuis {0} min) : msiexec {1} - {2}" -f $age, $p.ProcessId, $line)
        & taskkill.exe /PID $p.ProcessId /T /F | Out-Null
    }
    for ($i = 0; $i -lt 15 -and ((@(Open).Count -gt 0) -or (Held)); $i++) { Start-Sleep -Seconds 2 }
    if ((@(Open).Count -gt 0) -or (Held)) {
        Write-Output 'Windows Installer reste occupe : arret du service Windows Installer.'
        Stop-Service msiserver -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 3
    }
}

if ((@(Open).Count -eq 0) -and -not (Held)) {
    # L'agent reessaie sa mise a jour au contact suivant, sans attendre ni compter les essais refuses.
    Remove-Item 'C:\ProgramData\loco-client\agent-update.json' -Force -ErrorAction SilentlyContinue
    Write-Output 'Windows Installer est libre : la mise a jour de l agent repartira a son prochain contact.'
} else {
    Write-Output 'Windows Installer reste occupe : redemarrez le poste.'
    exit 1
}
'''

# Réinitialise Windows Update comme le font les outils de gestion de parc (et l'utilitaire de résolution des problèmes de
# Microsoft) : services arrêtés, cache de téléchargement et catalogue des signatures mis de côté, services relancés.
# Le proxy WinHTTP n'est jamais touché (il peut être celui de l'entreprise) : il est seulement affiché. Sorties sans
# accent (page de code du poste).
RESET_WU_WINDOWS = r'''# loco - Reinitialiser Windows Update : services arretes, cache vide (SoftwareDistribution, catroot2), services relances.
$ErrorActionPreference = 'Continue'
$services = 'wuauserv', 'usosvc', 'bits', 'dosvc', 'cryptsvc'

foreach ($s in $services) { Stop-Service -Name $s -Force -ErrorAction SilentlyContinue }
for ($i = 0; $i -lt 30; $i++) {
    $running = @(Get-Service -Name 'wuauserv', 'bits', 'cryptsvc' -ErrorAction SilentlyContinue | Where-Object { $_.Status -ne 'Stopped' })
    if ($running.Count -eq 0) { break }
    Start-Sleep -Seconds 2
}

$stamp = Get-Date -Format 'yyyyMMddHHmmss'
$ok = $true
foreach ($dir in (Join-Path $env:SystemRoot 'SoftwareDistribution'), (Join-Path $env:SystemRoot 'System32\catroot2')) {
    if (-not (Test-Path $dir)) { continue }
    $leaf = Split-Path $dir -Leaf
    $moved = $false
    # Le service de chiffrement (cryptsvc) redemarre de lui-meme des qu'un programme verifie une signature et reprend
    # catroot2 : on l'arrete juste avant chaque essai (vu en vrai : acces refuse au premier essai).
    for ($try = 1; $try -le 5 -and -not $moved; $try++) {
        if ($leaf -eq 'catroot2') { Stop-Service -Name cryptsvc -Force -ErrorAction SilentlyContinue }
        try {
            Rename-Item -Path $dir -NewName ($leaf + '.loco-' + $stamp) -ErrorAction Stop
            $moved = $true
            Write-Output ('Mis de cote : ' + $dir)
        } catch {
            $why = $_.Exception.Message
            Start-Sleep -Seconds 2
        }
    }
    if (-not $moved) {
        if ($leaf -eq 'catroot2') {
            # Sans gravite : catroot2 (catalogue des signatures) se reconstruit seul ; SoftwareDistribution suffit le plus souvent.
            Write-Output ('catroot2 laisse en place (utilise par le service de chiffrement : ' + $why + ') : sans gravite.')
        } else {
            $ok = $false
            Write-Output ('Impossible de mettre de cote ' + $dir + ' : ' + $why)
        }
    }
    # Copies des reinitialisations precedentes : gardees une semaine.
    Get-ChildItem -Path (Split-Path $dir -Parent) -Filter ($leaf + '.loco-*') -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.CreationTime -lt (Get-Date).AddDays(-7) } |
        ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }
}

foreach ($s in 'cryptsvc', 'bits', 'wuauserv', 'usosvc', 'dosvc') { Start-Service -Name $s -ErrorAction SilentlyContinue }
Get-Service -Name 'wuauserv', 'bits', 'cryptsvc' -ErrorAction SilentlyContinue | ForEach-Object { Write-Output ('Service ' + $_.Name + ' : ' + $_.Status) }
Write-Output 'Proxy WinHTTP du poste (utilise par Windows Update) :'
& netsh.exe winhttp show proxy | Where-Object { $_.Trim() -ne '' } | ForEach-Object { Write-Output ('  ' + $_.Trim()) }
if ($ok) {
    Write-Output 'Windows Update reinitialise : lancez une nouvelle recherche depuis loco (inventaire ou mise a jour).'
} else {
    Write-Output 'Reinitialisation incomplete : redemarrez le poste puis relancez ce script.'
    exit 1
}
'''

BUILTINS = [
    {
        "flag": "nvidia_driver",
        "name": "Pilote NVIDIA — dernière version",
        "platform": "windows",
        "description": "Installe ou met à jour le dernier pilote NVIDIA Game Ready (DCH) du poste, directement depuis NVIDIA.",
        "content": NVIDIA_WINDOWS,
    },
    {
        "flag": "repair_windows",
        "name": "Réparer Windows (DISM + SFC)",
        "platform": "windows",
        "description": "Répare l'image Windows avec DISM /RestoreHealth puis vérifie les fichiers système avec SFC /scannow.",
        "content": REPAIR_WINDOWS,
    },
    {
        "flag": "unblock_msi_windows",
        "name": "Libérer Windows Installer",
        "platform": "windows",
        "description": "Arrête l'installation qui occupe Windows Installer (toutes les installations échouent en 1618, y "
                       "compris la mise à jour de l'agent loco) ; Windows l'annule proprement. L'agent réessaie ensuite.",
        "content": UNBLOCK_MSI_WINDOWS,
    },
    {
        "flag": "reset_wu_windows",
        "name": "Réinitialiser Windows Update",
        "platform": "windows",
        "description": "Quand Windows Update échoue toujours alors que le réseau fonctionne : arrête ses services, met "
                       "de côté son cache (SoftwareDistribution, catroot2) et les relance. Affiche le proxy WinHTTP.",
        "content": RESET_WU_WINDOWS,
    },
    {
        "flag": "clean_temp_windows",
        "name": "Nettoyer les fichiers temporaires",
        "platform": "windows",
        "description": "Vide les dossiers Temp, le cache de Windows Update et la corbeille, puis indique l'espace libéré.",
        "content": CLEAN_TEMP_WINDOWS,
    },
]


def seed(conn, now):
    """Insère les scripts intégrés absents, une seule fois chacun (drapeau en base) : une suppression par l'admin tient.
    Un script intégré que personne n'a modifié (toujours signé « loco ») suit sa dernière version : un correctif du
    script (vu en vrai : catroot2 refusé) arrive ainsi aux serveurs déjà installés ; une version retouchée reste à qui
    l'a retouchée."""
    for item in BUILTINS:
        key = "seed_script_" + item["flag"]
        if conn.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
            row = conn.execute("SELECT id, content, description FROM scripts WHERE name=? AND platform=? AND updated_by='loco'",
                               (item["name"], item["platform"])).fetchone()
            if row and (row[1] != item["content"] or row[2] != item["description"]):
                conn.execute("UPDATE scripts SET content=?, description=?, version=version+1, updated_at=? WHERE id=?",
                             (item["content"], item["description"], now, row[0]))
            continue
        conn.execute("INSERT INTO scripts (name, description, platform, content, created_at, updated_at, updated_by) "
                     "VALUES (?,?,?,?,?,?,'loco')",
                     (item["name"], item["description"], item["platform"], item["content"], now, now))
        conn.execute("INSERT INTO settings (key, value) VALUES (?, '1')", (key,))
