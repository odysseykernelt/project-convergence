/**
 * 面板请求载荷构造（纯函数，供单测与 client.js 对齐）。
 * client.js 在 DSH 宿主 bundle 里无法 require 相对模块，那里有一份同逻辑的
 * 内联副本（见 lib/client.js 的 build*Payload），两处需保持同步。
 */

/** 人格开关：personaId 留空时不下发，避免把已绑定的人格库静默清空。 */
export function buildPersonaSwitchPayload({ personaEnabled, personaId }) {
  const body = { personaEnabled: personaEnabled === true }
  const id = String(personaId || '').trim()
  if (id) body.personaId = id
  return body
}

/** 路径类字段（projectDir/personaDir）：留空 = 保持现状，不下发空串覆盖。 */
export function buildMemoryPathPayload(field, value) {
  const body = {}
  const v = String(value || '').trim()
  if (v) body[field] = v
  return body
}

/**
 * tuner 自身配置（含自定义记忆库根，默认关闭）：
 * - 未勾选且未设置：不下发 memoryRoot
 * - 未勾选但已设置：下发 '' 表示关闭并清除（唯一清除入口）
 * - 勾选且填了路径：下发 trim 后的路径
 * - 勾选但留空且已设置：不下发（保持现有路径）
 * - 勾选但留空且未设置：不提交，返回错误提示
 */
export function buildTunerConfigPayload({ python, memoryRootChecked, memoryRoot, memoryRootSet }) {
  const body = { python: String(python || '').trim() || 'python' }
  const p = String(memoryRoot || '').trim()
  if (memoryRootChecked) {
    if (p) {
      body.memoryRoot = p
    } else if (!memoryRootSet) {
      return { error: '请填写自定义记忆库根的绝对路径，或取消勾选' }
    }
  } else if (memoryRootSet) {
    body.memoryRoot = ''
  }
  return { body }
}
