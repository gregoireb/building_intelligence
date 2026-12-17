import { useMemo } from 'react'
import qrcode from 'qrcode-generator'

interface QrCodeProps {
  value: string
  /** Rendered size in CSS pixels. */
  size?: number
  label: string
}

/** QR code drawn as one SVG path (no innerHTML, no network). */
export function QrCode({ value, size = 192, label }: QrCodeProps): JSX.Element {
  const { path, count } = useMemo(() => {
    const qr = qrcode(0, 'M')
    qr.addData(value)
    qr.make()
    const modules = qr.getModuleCount()
    const parts: string[] = []
    for (let row = 0; row < modules; row += 1) {
      for (let col = 0; col < modules; col += 1) {
        if (qr.isDark(row, col)) parts.push(`M${col + 4},${row + 4}h1v1h-1z`)
      }
    }
    return { path: parts.join(''), count: modules + 8 } // 4-module quiet zone
  }, [value])

  return (
    <svg
      role="img"
      aria-label={label}
      width={size}
      height={size}
      viewBox={`0 0 ${count} ${count}`}
      shapeRendering="crispEdges"
      className="rounded-lg border border-slate-200 bg-white"
    >
      <rect width={count} height={count} fill="#fff" />
      <path d={path} fill="#000" />
    </svg>
  )
}
