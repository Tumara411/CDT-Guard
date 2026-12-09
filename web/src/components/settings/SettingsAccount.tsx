import { useState } from 'react'
import { Check, Copy, Github, Info, Palette, UserRound } from 'lucide-react'
import type { SceneMode, Settings, ThemeMode } from '../../types'
import { Segmented } from '../ui'

type Props = {
  form: Settings
  scene: SceneMode
  newUsername: string
  newPassword: string
  onUsernameChange: (value: string) => void
  onPasswordChange: (value: string) => void
  onThemeChange: (next: ThemeMode) => void
  onSelectScene: (next: SceneMode) => void
}

export default function SettingsAccount({
  form,
  scene,
  newUsername,
  newPassword,
  onUsernameChange,
  onPasswordChange,
  onThemeChange,
  onSelectScene,
}: Props) {
  const [copiedCmd, setCopiedCmd] = useState('')
  const repo = form.repo || 'Tumara411/CDT-Guard'
  const version = form.version || '1.0.0'
  const composeCmd = 'docker compose pull && docker compose up -d'
  const scriptCmd = `curl -fsSL https://raw.githubusercontent.com/${repo}/main/install.sh | sudo bash`

  function copyCmd(key: string, cmd: string) {
    void navigator.clipboard?.writeText(cmd)
    setCopiedCmd(key)
    window.setTimeout(() => setCopiedCmd((cur) => (cur === key ? '' : cur)), 1800)
  }

  return (
    <div className="ops-stack">
      <div className="account-card ops-card">
        <div className="section-head" style={{ marginBottom: 4 }}>
          <h2>
            <UserRound size={14} /> 管理员登录凭证
          </h2>
          <span className="section-sub">修改后其它设备会话自动退出</span>
        </div>
        <div className="grid-2">
          <div className="field">
            <label htmlFor="newuser">管理员用户名</label>
            <input
              id="newuser"
              className="input"
              value={newUsername}
              onChange={(e) => onUsernameChange(e.target.value)}
              placeholder="至少 3 个字符"
              autoComplete="username"
            />
          </div>
          <div className="field">
            <label htmlFor="newpw">新登录密码</label>
            <input
              id="newpw"
              className="input"
              type="password"
              value={newPassword}
              onChange={(e) => onPasswordChange(e.target.value)}
              placeholder="留空不修改，至少 10 个字符"
              autoComplete="new-password"
            />
          </div>
        </div>
      </div>

      <div className="account-card ops-card">
        <div className="section-head" style={{ marginBottom: 4 }}>
          <h2>
            <Palette size={14} /> 界面与互动背景
          </h2>
        </div>
        <div className="grid-2">
          <div className="field">
            <label>深浅模式</label>
            <Segmented
              value={form.theme}
              options={[
                { value: 'light', label: '浅色' },
                { value: 'dark', label: '深色' },
                { value: 'system', label: '跟随系统' },
              ]}
              onChange={(value) => onThemeChange(value as ThemeMode)}
            />
          </div>
          <div className="field">
            <label>顶栏墨池锦鲤</label>
            <Segmented
              value={scene}
              options={[
                { value: 'koi', label: '锦鲤游动' },
                { value: 'off', label: '收起静默' },
              ]}
              onChange={(value) => onSelectScene(value as SceneMode)}
            />
          </div>
        </div>
      </div>

      <div className="account-card ops-card">
        <div className="section-head" style={{ marginBottom: 4 }}>
          <h2>
            <Info size={14} /> 关于与升级
          </h2>
          <a
            className="about-repo"
            href={`https://github.com/${repo}`}
            target="_blank"
            rel="noopener noreferrer"
            style={{ padding: '4px 10px', fontSize: 12 }}
          >
            <Github size={13} />
            <span className="tnum">v{version}</span>
          </a>
        </div>

        <div className="update-cmd-group">
          <div className="update-cmd-row">
            <span className="update-cmd-label">Docker Compose 升级</span>
            <code className="mono">{composeCmd}</code>
            <button
              type="button"
              className="btn ghost icon sm"
              title="复制命令"
              onClick={() => copyCmd('dc', composeCmd)}
            >
              {copiedCmd === 'dc' ? <Check size={12} /> : <Copy size={12} />}
            </button>
          </div>
          <div className="update-cmd-row">
            <span className="update-cmd-label">一键脚本升级</span>
            <code className="mono">{scriptCmd}</code>
            <button
              type="button"
              className="btn ghost icon sm"
              title="复制命令"
              onClick={() => copyCmd('sh', scriptCmd)}
            >
              {copiedCmd === 'sh' ? <Check size={12} /> : <Copy size={12} />}
            </button>
          </div>
        </div>

        <div className="hint" style={{ display: 'flex', flexDirection: 'column', gap: 4, marginTop: 4 }}>
          <span>
            数据持久化位于挂载目录 <code>/data</code>（含加密库与主密钥），备份直接打包该目录即可；健康探活：
            <code>GET /api/health</code>。
          </span>
          <span>
            开源致谢：
            <a href="https://github.com/BeacherZ/cdt-management" target="_blank" rel="noopener noreferrer">
              cdt-management
            </a>
            {' · '}
            <a href="https://github.com/monitor-probe/monitor" target="_blank" rel="noopener noreferrer">
              Monitor
            </a>
            {' · '}
            <a href="https://github.com/Ethan2258/monitor-theme-Glyphscape" target="_blank" rel="noopener noreferrer">
              Glyphscape
            </a>
            {' · '}
            <a href="https://github.com/stqfdyr/ascii-pond" target="_blank" rel="noopener noreferrer">
              ascii-pond
            </a>
            {' · '}
            <a href="https://github.com/Finb/Bark" target="_blank" rel="noopener noreferrer">
              Bark
            </a>
            （均为 MIT）
          </span>
        </div>
      </div>
    </div>
  )
}
