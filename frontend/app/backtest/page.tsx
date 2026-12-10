import { DashboardShell } from "@/components/dashboard/dashboard-shell"
import { BacktestPanel } from "@/features/research/components/backtest-panel"

export default function BacktestPage() {
  return (
    <DashboardShell>
      <BacktestPanel />
    </DashboardShell>
  )
}
