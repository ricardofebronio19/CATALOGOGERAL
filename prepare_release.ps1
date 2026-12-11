#!/usr/bin/env powershell
# Script para preparar release v2.4.0

param(
    [switch]$BuildOnly,
    [switch]$CreateRelease,
    [switch]$SkipBuild
)

Write-Host "=== Preparando Release v2.4.0 ===" -ForegroundColor Green

if (!(Test-Path "build.bat")) {
    Write-Error "Execute este script no diretorio raiz do projeto!"
    exit 1
}

if (Test-Path "dist") {
    Write-Host "Limpando builds anteriores..." -ForegroundColor Yellow
    Remove-Item -Path "dist" -Recurse -Force
}

if (Test-Path "Output") {
    Write-Host "Limpando instaladores anteriores..." -ForegroundColor Yellow
    Remove-Item -Path "Output" -Recurse -Force
}

if (!$SkipBuild) {
    Write-Host "Iniciando build da aplicacao..." -ForegroundColor Cyan

    $createInstaller = if ($BuildOnly) { '0' } else { '1' }
    $innoCompiler = 'C:\PROGRA~2\Inno Setup 6\ISCC.exe'

    $buildCommand = "set CREATE_INSTALLER=$createInstaller & set INCLUDE_DB=1 & set INNO_COMPILER=$innoCompiler & call build.bat"
    cmd /v:on /c $buildCommand

    if ($LASTEXITCODE -ne 0) {
        Write-Error "Falha no build! Verifique os erros acima."
        exit 1
    }

    Write-Host "Build concluido com sucesso!" -ForegroundColor Green
}

if ($BuildOnly) {
    Write-Host "Build concluido. O executavel foi gerado em dist/. O instalador foi pulado porque o modo e BuildOnly." -ForegroundColor Yellow
    exit 0
}

$installerPath = "Output\instalador_CatalogoDePecas_v2.4.0.exe"
if (!(Test-Path $installerPath)) {
    Write-Error "Instalador nao encontrado em: $installerPath"
    exit 1
}

Write-Host "Instalador criado: $installerPath" -ForegroundColor Green

$tagName = "v2.4.0"
$releaseName = "CatalogoDePecas v2.4.0"
$releaseNotes = @"
# Catalogo de Pecas v2.4.0

### Ajustes e Melhorias
- Ajuste de compatibilidade de versoes com prefixo `v` no mecanismo de atualizacao automatica.
- Preparacao final do pacote e do instalador para a versao 2.4.0.

## Instalacao

### Nova Instalacao
1. Baixe o instalador abaixo
2. Execute como administrador
3. Siga as instrucoes do instalador

### Atualizacao Automatica
- Usuarios de versoes anteriores serao notificados automaticamente
- Clique em "Baixar e Instalar" quando a notificacao aparecer

## Arquivos de Release

- **instalador_CatalogoDePecas_v2.4.0.exe** - Instalador completo (~35MB)

---
**Compatibilidade:** Windows 10/11
**Data:** 11/12/2026
"@

if ($CreateRelease) {
    Write-Host "Criando release no GitHub..." -ForegroundColor Cyan

    if (!(Get-Command gh -ErrorAction SilentlyContinue)) {
        Write-Error "GitHub CLI (gh) nao esta instalado. Instale em: https://cli.github.com/"
        Write-Host "Alternativamente, crie o release manualmente em: https://github.com/ricardofebronio19/CATALOGOGERAL/releases/new" -ForegroundColor Yellow
        Write-Host "Tag: $tagName" -ForegroundColor White
        Write-Host "Titulo: $releaseName" -ForegroundColor White
        Write-Host "Arquivo: $installerPath" -ForegroundColor White
        exit 1
    }

    try {
        gh release create $tagName $installerPath --title $releaseName --notes $releaseNotes --repo "ricardofebronio19/CATALOGOGERAL"

        Write-Host "Release criado com sucesso!" -ForegroundColor Green
        Write-Host "URL: https://github.com/ricardofebronio19/CATALOGOGERAL/releases/tag/$tagName" -ForegroundColor Cyan

        Write-Host "Atualizando configuracao de atualizacao..." -ForegroundColor Yellow

        $updateConfig = @{
            latest_version = "2.4.0"
            download_url = "https://github.com/ricardofebronio19/CATALOGOGERAL/releases/download/v2.4.0/instalador_CatalogoDePecas_v2.4.0.exe"
            release_notes = "CatalogoDePecas v2.4.0`nRelease oficial para distribuicao e atualizacao automatica.`nAjuste de compatibilidade de versoes com prefixo v no mecanismo de update.`nPreparacao final do pacote e do instalador para a versao 2.4.0."
            size_mb = "42"
        } | ConvertTo-Json -Depth 10

        $updateConfig | Out-File -FilePath "update_config.json" -Encoding UTF8

        Write-Host "Configuracao de atualizacao preparada em: update_config.json" -ForegroundColor Green
        Write-Host "Lembre-se de fazer commit e push deste arquivo para ativar as atualizacoes automaticas!" -ForegroundColor Yellow
    }
    catch {
        Write-Error "Erro ao criar release: $_"
        Write-Host "Crie o release manualmente em: https://github.com/ricardofebronio19/CATALOGOGERAL/releases/new" -ForegroundColor Yellow
        exit 1
    }
}

Write-Host "`n=== Preparacao Concluida ===" -ForegroundColor Green
Write-Host "Instalador: $installerPath" -ForegroundColor White
Write-Host "Notas de release prontas para o GitHub." -ForegroundColor White
Write-Host "Config de atualizacao: update_config.json" -ForegroundColor White

if (!$CreateRelease) {
    Write-Host "`nPara criar o release no GitHub, execute:" -ForegroundColor Yellow
    Write-Host ".\prepare_release.ps1 -CreateRelease" -ForegroundColor White
}
