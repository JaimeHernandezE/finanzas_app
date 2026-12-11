import { useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import axios from 'axios'
import { useAuth } from '@/context/AuthContext'
import { backupBdApi } from '@/api'
import { apiErrorMessage } from '@/utils/apiErrorMessage'
import styles from './RespaldoBdPage.module.scss'

const CONFIRMACION_TEXTO = 'RESTAURAR_BD'
const CONFIRMACION_EMERGENCIA = 'IMPORTAR_MODO_EMERGENCIA'

function parseFilenameFromContentDisposition(cd: string | undefined): string | null {
  if (!cd) return null
  const m = /filename\*?=(?:UTF-8''|")?([^";\n]+)/i.exec(cd)
  if (m?.[1]) return m[1].replace(/^"|"$/g, '')
  return null
}

function descargarBlob(blob: Blob, nombre: string) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = nombre
  a.rel = 'noopener'
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
}

function mensajeErrorImport(e: unknown): string {
  if (axios.isAxiosError(e)) {
    const d = e.response?.data as { error?: string; detail?: unknown }
    if (typeof d?.error === 'string' && d.error) return d.error
    if (typeof d?.detail === 'string' && d.detail) return d.detail
    if (Array.isArray(d?.detail)) return d.detail.map((x) => String(x)).join(' ')
    if (e.response?.status === 403) {
      return (
        'No tienes permiso para importar (403). Hace falta rol ADMIN y, en producción, '
        + 'ALLOW_DB_IMPORT=true durante una ventana controlada.'
      )
    }
  }
  return apiErrorMessage(e)
}

export default function RespaldoBdPage() {
  const { user } = useAuth()
  const [exportando, setExportando] = useState(false)
  const [subiendo, setSubiendo] = useState(false)
  const [importando, setImportando] = useState(false)
  const [archivo, setArchivo] = useState<File | null>(null)
  const [confirmTexto, setConfirmTexto] = useState('')
  const [confirmEmergencia, setConfirmEmergencia] = useState('')
  const [modoEmergencia, setModoEmergencia] = useState(false)
  const [msgOk, setMsgOk] = useState<string | null>(null)
  const [msgErr, setMsgErr] = useState<string | null>(null)

  if (user?.rol !== 'ADMIN') {
    return <Navigate to="/configuracion" replace />
  }

  const handleDescargar = async () => {
    setExportando(true)
    setMsgOk(null)
    setMsgErr(null)
    try {
      const res = await backupBdApi.descargarDump()
      const blob = res.data
      const name =
        parseFilenameFromContentDisposition(res.headers['content-disposition']) ??
        `finanzas_pg_${new Date().toISOString().slice(0, 16).replace(/[-:T]/g, '')}.sql.gz`
      descargarBlob(blob, name)
      setMsgOk('Descarga iniciada. Revisa la carpeta de descargas del navegador.')
    } catch (e: unknown) {
      setMsgErr(apiErrorMessage(e))
    } finally {
      setExportando(false)
    }
  }

  const handleSubirDrive = async () => {
    setSubiendo(true)
    setMsgOk(null)
    setMsgErr(null)
    try {
      const { data } = await backupBdApi.subirDumpADrive()
      setMsgOk(
        `Subido: ${data.archivo}. En Drive quedan como máximo los 2 respaldos más recientes (${data.eliminados_en_drive} archivo(s) antiguo(s) eliminado(s)).`
      )
    } catch (e: unknown) {
      if (axios.isAxiosError(e)) {
        const d = e.response?.data as { error?: string; detail?: unknown }
        const detailStr =
          typeof d?.detail === 'string'
            ? d.detail
            : Array.isArray(d?.detail)
              ? d.detail.map((x) => String(x)).join(' ')
              : undefined
        setMsgErr(d?.error ?? detailStr ?? apiErrorMessage(e))
      } else {
        setMsgErr(apiErrorMessage(e))
      }
    } finally {
      setSubiendo(false)
    }
  }

  const handleImportar = async () => {
    if (!archivo) return
    setImportando(true)
    setMsgOk(null)
    setMsgErr(null)
    try {
      const emergencia =
        modoEmergencia && confirmEmergencia.trim() === CONFIRMACION_EMERGENCIA
          ? confirmEmergencia.trim()
          : undefined
      const { data } = await backupBdApi.importarDump(
        archivo,
        confirmTexto.trim(),
        emergencia,
      )
      setMsgOk(data.mensaje ?? 'Importación completada.')
      setArchivo(null)
      setConfirmTexto('')
      setConfirmEmergencia('')
      setModoEmergencia(false)
    } catch (e: unknown) {
      const msg = mensajeErrorImport(e)
      setMsgErr(msg)
      if (
        axios.isAxiosError(e) &&
        e.response?.status === 503 &&
        /emergencia|incompleta|usuarios/i.test(msg)
      ) {
        setModoEmergencia(true)
      }
    } finally {
      setImportando(false)
    }
  }

  const puedeImportar =
    Boolean(archivo) &&
    confirmTexto.trim() === CONFIRMACION_TEXTO &&
    !importando &&
    (!modoEmergencia || confirmEmergencia.trim() === CONFIRMACION_EMERGENCIA)

  return (
    <div className={`${styles.page} ${styles.fadeUp}`}>
      <Link to="/configuracion" className={styles.backLink}>
        ← Configuración
      </Link>
      <h1 className={styles.titulo}>Respaldo PostgreSQL</h1>

      <p className={styles.advertenciaInstancia}>
        Herramienta de <strong>operación de instancia</strong>: afecta a toda la base de datos
        del servidor (todos los usuarios y espacios). No sustituye al respaldo por espacio en
        Configuración → Respaldo espacio.
      </p>

      <p className={styles.advertencia}>
        Solo administradores. Los archivos son volcados en formato SQL plano comprimido (.sql.gz), compatibles
        con la importación de esta misma pantalla. La importación <strong>reemplaza por completo</strong> los
        datos actuales de la base de datos.
      </p>

      <section className={styles.card}>
        <h2 className={styles.cardTitulo}>Exportar</h2>
        <p className={styles.descripcion}>
          Descarga un respaldo al equipo o súbelo a la carpeta de Google Drive configurada en el servidor
          (se conservan solo los dos archivos más recientes con prefijo finanzas_pg_).
        </p>
        <div className={styles.acciones}>
          <button
            type="button"
            className={styles.btnPrimario}
            disabled={exportando}
            onClick={() => void handleDescargar()}
          >
            {exportando ? 'Generando…' : 'Descargar .sql.gz'}
          </button>
          <button
            type="button"
            className={styles.btnSecundario}
            disabled={subiendo}
            onClick={() => void handleSubirDrive()}
          >
            {subiendo ? 'Subiendo…' : 'Subir a Google Drive'}
          </button>
        </div>
      </section>

      <section className={styles.card}>
        <h2 className={styles.cardTitulo}>Importar (peligroso)</h2>
        <p className={styles.descripcion}>
          Sube un .sql.gz generado desde esta app. Escribe <code>{CONFIRMACION_TEXTO}</code> en el campo de
          confirmación.
        </p>
        <input
          type="file"
          accept=".gz,.sql,.sql.gz,application/gzip,application/sql,text/plain"
          className={styles.inputFile}
          disabled={importando}
          onChange={(e) => setArchivo(e.target.files?.[0] ?? null)}
        />
        <input
          type="text"
          className={styles.inputConfirm}
          placeholder={`Escribe ${CONFIRMACION_TEXTO}`}
          value={confirmTexto}
          disabled={importando}
          onChange={(e) => setConfirmTexto(e.target.value)}
          autoComplete="off"
        />
        {modoEmergencia ? (
          <>
            <p className={styles.advertencia}>
              La base quedó incompleta (p. ej. tras un intento fallido). Escribe también{' '}
              <code>{CONFIRMACION_EMERGENCIA}</code> para forzar la restauración.
            </p>
            <input
              type="text"
              className={styles.inputConfirm}
              placeholder={`Escribe ${CONFIRMACION_EMERGENCIA}`}
              value={confirmEmergencia}
              disabled={importando}
              onChange={(e) => setConfirmEmergencia(e.target.value)}
              autoComplete="off"
            />
          </>
        ) : null}
        <div className={styles.acciones}>
          <button
            type="button"
            className={styles.btnPrimario}
            disabled={!puedeImportar}
            onClick={() => void handleImportar()}
          >
            {importando ? 'Restaurando…' : 'Restaurar base de datos'}
          </button>
        </div>
      </section>

      {msgOk ? <p className={styles.resultadoOk}>{msgOk}</p> : null}
      {msgErr ? <p className={styles.resultadoError}>{msgErr}</p> : null}
    </div>
  )
}
