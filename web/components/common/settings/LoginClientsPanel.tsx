'use client';

import {useCallback, useEffect, useState} from 'react';
import {MonitorSmartphone, Plus, Trash2} from 'lucide-react';
import {errText, loginClientApi} from '@/lib/api';
import {useAuth} from '@/lib/auth-context';
import {useI18n} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import {fmtDateTime} from '@/lib/format';
import {REPO_URL} from '@/lib/repo';
import type {LoginClient} from '@/lib/types';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {CopyButton} from '@/components/ui/copy-button';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

/**
 * 管理面「本地登录器」面板（见 docs/local-login-client.md）。
 *
 * 与「访问令牌」面板是**两件不同的事**，刻意不合并成一张表：
 *
 *   · 访问令牌 = 给脚本 / CI 免登录调管理接口的长期凭据（`wbt_`）；
 *   · 本地登录器 = 用户自己电脑上那个 Windows 程序的设备令牌（`wbc_`），
 *     权限面只有「发起登录 / 提交回调 / 导入账号」。
 *
 * 合并成一张表的话，用户会把两者当成同一种东西：给脚本发一枚 `wbc_`（脚本用不了），
 * 或者把登录器当成「不受约束的 API 令牌」而随手分发。
 *
 * **配对码只能生成、不能列出来**：它是一次性的、10 分钟过期，且明文只在
 * 生成那一刻返回一次。要用就当场抄给登录器。
 */
export function LoginClientsPanel() {
  const {t} = useI18n();
  const {isAdmin, canAddAccount} = useAuth();
  const [clients, setClients] = useState<LoginClient[]>([]);
  const [pairing, setPairing] = useState<{code: string; expires_in: number} | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setClients(await loginClientApi.list());
    } catch (e) {
      notify.err(errText(e));
    }
  }, []);

  useEffect(() => {
    // 设备列表只对会话管理员开放（吊销凭据的入口不对凭据自己开放）。
    // operator 能看到「生成配对码」这一半，但看不到列表——服务端也是这么分的。
    if (isAdmin) void load();
  }, [load, isAdmin]);

  if (!canAddAccount) {
    // 生成配对码要求「添加账号」权限（admin / operator）；viewer 连这一半都
    // 用不了。设备列表另有一条更严的线（只给管理员），见下面的 isAdmin 判断。
    //
    // 这里**不**复用「访问令牌」那块的管理员提示：那段讲的是「访问令牌能免登录
    // 调管理接口」，拿来解释「生成不了配对码」会让用户去找管理员改错的东西。
    return (
      <div className="rounded-[20px] bg-muted p-8 text-center text-sm">
        <div className="font-medium">{t('settings.loginClientNoPermission')}</div>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* ── 生成配对码 ── */}
      <div className="rounded-[20px] bg-muted p-4">
        <div className="mb-1 text-sm font-medium">{t('settings.loginClientNew')}</div>
        <div className="mb-3 text-[11px] text-muted-foreground">
          {t('settings.loginClientNewDesc')}
        </div>
        <Button
          className="rounded-full"
          disabled={busy}
          onClick={async () => {
            setBusy(true);
            try {
              const r = await loginClientApi.createPairing();
              setPairing(r);
              notify.ok(t('settings.loginClientPairingCreated'));
            } catch (e) {
              notify.err(errText(e));
            } finally {
              setBusy(false);
            }
          }}
        >
          <Plus />
          {t('settings.loginClientCreatePairing')}
        </Button>
        {/* 光有配对码不够：exe 在发布页上，而这一页是用户唯一知道「要装个
            东西」的地方。不给链接的话，下一步就是自己去找仓库。 */}
        <a
          href={`${REPO_URL}/releases/latest`}
          target="_blank"
          rel="noreferrer"
          className="ml-3 text-[11px] text-muted-foreground underline underline-offset-2 hover:text-foreground"
        >
          {t('settings.loginClientDownload')}
        </a>
      </div>

      {/* ── 配对码（仅此一次）── */}
      {pairing && (
        <div className="rounded-[20px] border border-amber-500/40 bg-amber-500/5 p-4">
          <div className="mb-1 text-sm font-medium">{t('settings.loginClientPairingCreated')}</div>
          <div className="mb-2 text-[11px] text-muted-foreground">
            {t('settings.loginClientPairingDesc')}
          </div>
          <div className="flex items-center gap-2">
            <code className="min-w-0 flex-1 truncate rounded-lg bg-background px-3 py-2 font-mono text-xs tracking-widest">
              {pairing.code}
            </code>
            <CopyButton value={pairing.code} label={t('settings.tokensCopy')} />
            <Button
              variant="ghost"
              size="sm"
              className="rounded-full text-xs"
              onClick={() => setPairing(null)}
            >
              {t('common.close')}
            </Button>
          </div>
        </div>
      )}

      <div className="rounded-[20px] bg-muted p-4 text-[11px] text-muted-foreground">
        {t('settings.loginClientScopeHint')}
      </div>

      {!isAdmin && (
        <div className="rounded-[20px] bg-muted p-4 text-[11px] text-muted-foreground">
          {t('settings.loginClientListAdminOnly')}
        </div>
      )}

      {/* ── 列表（仅管理员）── */}
      {isAdmin && (
        <div className="overflow-hidden rounded-[20px] bg-muted">
          <Table>
            <TableHeader>
              <TableRow className="border-b border-border/60 hover:bg-transparent">
                <TableHead className="pl-4 text-[11px] text-muted-foreground">
                  {t('settings.tokensColName')}
                </TableHead>
                <TableHead className="text-[11px] text-muted-foreground">
                  {t('settings.tokensColPrefix')}
                </TableHead>
                <TableHead className="text-[11px] text-muted-foreground">
                  {t('settings.tokensColLastUsed')}
                </TableHead>
                <TableHead className="pr-4 text-right text-[11px] text-muted-foreground">
                  {t('accounts.colActions')}
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {clients.map((c) => (
                <TableRow key={c.id} className="border-b border-border/40">
                  <TableCell className="pl-4 text-sm font-medium">{c.name}</TableCell>
                  <TableCell className="font-mono text-xs text-muted-foreground">
                    {c.prefix}…
                  </TableCell>
                  <TableCell className="text-xs text-muted-foreground">
                    <div className="flex items-center gap-2">
                      {c.last_used_at ? (
                        <span>
                          {fmtDateTime(c.last_used_at)}
                          {c.last_used_ip ? ` · ${c.last_used_ip}` : ''}
                        </span>
                      ) : (
                        <span>{t('settings.tokensNeverUsed')}</span>
                      )}
                      {!c.enabled && (
                        <Badge variant="secondary" className="rounded-full">
                          {t('settings.tokensDisable')}
                        </Badge>
                      )}
                    </div>
                  </TableCell>
                  <TableCell className="pr-4 text-right">
                    <div className="flex justify-end gap-1">
                      <Button
                        variant="ghost"
                        size="sm"
                        className="h-7 rounded-full text-xs"
                        onClick={async () => {
                          try {
                            await loginClientApi.update(c.id, {enabled: !c.enabled});
                            void load();
                          } catch (e) {
                            notify.err(errText(e));
                          }
                        }}
                      >
                        {c.enabled ? t('settings.tokensDisable') : t('settings.tokensEnable')}
                      </Button>
                      <ConfirmDialog
                        title={t('settings.loginClientDeleteTitle', {name: c.name})}
                        description={t('settings.loginClientDeleteDesc')}
                        confirmText={t('keys.delete')}
                        destructive
                        onConfirm={async () => {
                          try {
                            await loginClientApi.remove(c.id);
                            notify.ok(t('keys.deleted'));
                            void load();
                          } catch (e) {
                            notify.err(errText(e));
                          }
                        }}
                        trigger={
                          <Button
                            variant="ghost"
                            size="icon"
                            className="h-7 w-7 rounded-md text-red-500 hover:text-red-600"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </Button>
                        }
                      />
                    </div>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          {!clients.length && (
            <EmptyState
              icon={MonitorSmartphone}
              title={t('settings.loginClientEmpty')}
              description={t('settings.loginClientEmptyDesc')}
              className="flex flex-col items-center justify-center py-12 text-center"
            />
          )}
        </div>
      )}
    </div>
  );
}
