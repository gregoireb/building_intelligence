import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'

interface CarbonChartRow {
  material: string
  carbon_kgco2e: number
}

interface CarbonChartProps {
  rows: CarbonChartRow[]
}

const MATERIAL_COLORS = ['#0f766e', '#1d4ed8', '#b45309', '#be123c', '#7c3aed', '#475569', '#15803d']

export function CarbonChart({ rows }: CarbonChartProps): JSX.Element {
  return (
    <div className="panel h-[360px] p-4">
      <h4 className="text-sm font-semibold text-ink">Embodied carbon by material</h4>
      <div className="mt-4 h-[290px]">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={rows} layout="vertical" margin={{ top: 8, right: 16, left: 8, bottom: 8 }}>
            <CartesianGrid strokeDasharray="3 3" stroke="#e2e8f0" />
            <XAxis type="number" tick={{ fontSize: 12 }} />
            <YAxis type="category" dataKey="material" width={90} tick={{ fontSize: 12 }} />
            <Tooltip
              formatter={(value: unknown) =>
                `${Number(typeof value === 'number' ? value : 0).toFixed(2)} kgCO2e`
              }
            />
            <Bar dataKey="carbon_kgco2e" radius={[0, 6, 6, 0]}>
              {rows.map((_, index) => (
                <Cell key={`cell-${index}`} fill={MATERIAL_COLORS[index % MATERIAL_COLORS.length]} />
              ))}
            </Bar>
          </BarChart>
        </ResponsiveContainer>
      </div>
    </div>
  )
}
