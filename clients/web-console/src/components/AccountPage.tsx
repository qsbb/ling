/**
 * 账号页：改登录名、改密码、退出登录。
 */
import { useState, type FormEvent } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { AlertIcon, ArrowLeftIcon } from './Icons';
import { QQIdentity } from './QQIdentity';
import '../settings.css';

interface AccountPageProps {
  username: string;
  owner?: boolean;
  onBack: () => void;
  onRenamed: (username: string) => void;
  onLogout: () => void;
}

export function AccountPage({ username, onBack, onRenamed, onLogout, owner }: AccountPageProps) {
  const [currentForName, setCurrentForName] = useState('');
  const [newName, setNewName] = useState('');
  const [namePending, setNamePending] = useState(false);
  const [nameError, setNameError] = useState<ExplainedError | null>(null);
  const [nameDone, setNameDone] = useState('');

  const [currentForPass, setCurrentForPass] = useState('');
  const [nextPass, setNextPass] = useState('');
  const [confirmPass, setConfirmPass] = useState('');
  const [passPending, setPassPending] = useState(false);
  const [passError, setPassError] = useState<ExplainedError | null>(null);
  const [passDone, setPassDone] = useState(false);

  const trimmedName = newName.trim();
  const nameChanged = trimmedName.length > 0 && trimmedName !== username;
  const nameTooShort = trimmedName.length > 0 && trimmedName.length < 3;
  const passTooShort = nextPass.length > 0 && nextPass.length < 8;
  const passMismatch = confirmPass.length > 0 && nextPass !== confirmPass;

  const submitName = async (event: FormEvent) => {
    event.preventDefault();
    if (!nameChanged || nameTooShort) return;
    setNamePending(true);
    setNameError(null);
    setNameDone('');
    try {
      const result = await api.changeAccount(currentForName, newName.trim());
      onRenamed(result.username);
      setNewName('');
      setCurrentForName('');
      setNameDone(`已改为「${result.username}」，其它设备上的登录已失效`);
    } catch (err) {
      setNameError(explainError(err));
    } finally {
      setNamePending(false);
    }
  };

  const submitPass = async (event: FormEvent) => {
    event.preventDefault();
    if (passTooShort || passMismatch) return;
    setPassPending(true);
    setPassError(null);
    setPassDone(false);
    try {
      await api.changePassword(currentForPass, nextPass);
      setCurrentForPass('');
      setNextPass('');
      setConfirmPass('');
      setPassDone(true);
    } catch (err) {
      setPassError(explainError(err));
    } finally {
      setPassPending(false);
    }
  };

  return (
    <section className="page page--narrow">
      <header className="page__head">
        <button type="button" className="back-link" onClick={onBack}>
          <ArrowLeftIcon /> 返回个人设置
        </button>
        <h1 className="page__title">账号</h1>
        <p className="page__subtitle">{owner ? '管理本人 QQ、登录名和密码。' : '管理登录名和密码。'}</p>
      </header>
      {owner && <QQIdentity />}

      <section className="card">
        <h2 className="card__title">登录名</h2>
        <p className="card__hint">当前：{username}</p>
        <form className="form" onSubmit={submitName}>
          <label className="field">
            <span className="field__label">新的登录名</span>
            <input
              className="input"
              value={newName}
              placeholder="输入新的登录名（不想改就留空）"
              onChange={(e) => setNewName(e.target.value)}
              autoComplete="username"
            />
          </label>
          {nameTooShort ? <p className="field__error">至少 3 个字符</p> : null}
          <label className="field">
            <span className="field__label">当前密码（确认是你在改）</span>
            <input
              className="input"
              type="password"
              value={currentForName}
              onChange={(e) => setCurrentForName(e.target.value)}
              autoComplete="current-password"
            />
          </label>
          {nameError ? (
            <p className="field__error">
              <AlertIcon /> {nameError.reason}
            </p>
          ) : null}
          {nameDone ? <p className="field__ok">{nameDone}</p> : null}
          <button
            type="submit"
            className="button"
            disabled={namePending || !nameChanged || !currentForName || nameTooShort}
          >
            {namePending ? '保存中…' : '保存登录名'}
          </button>
        </form>
      </section>

      <section className="card">
        <h2 className="card__title">密码</h2>
        <p className="card__hint">改完会吊销其它设备上的登录，当前这次保留。</p>
        <form className="form" onSubmit={submitPass}>
          <label className="field">
            <span className="field__label">当前密码</span>
            <input
              className="input"
              type="password"
              value={currentForPass}
              onChange={(e) => setCurrentForPass(e.target.value)}
              autoComplete="current-password"
            />
          </label>
          <label className="field">
            <span className="field__label">新密码</span>
            <input
              className="input"
              type="password"
              value={nextPass}
              onChange={(e) => setNextPass(e.target.value)}
              autoComplete="new-password"
            />
          </label>
          {passTooShort ? <p className="field__error">至少 8 个字符</p> : null}
          <label className="field">
            <span className="field__label">再输一次</span>
            <input
              className="input"
              type="password"
              value={confirmPass}
              onChange={(e) => setConfirmPass(e.target.value)}
              autoComplete="new-password"
            />
          </label>
          {passMismatch ? <p className="field__error">两次输入不一致</p> : null}
          {passError ? (
            <p className="field__error">
              <AlertIcon /> {passError.reason}
            </p>
          ) : null}
          {passDone ? <p className="field__ok">密码已更新</p> : null}
          <button
            type="submit"
            className="button"
            disabled={
              passPending || !currentForPass || !nextPass || passTooShort || passMismatch
            }
          >
            {passPending ? '保存中…' : '保存密码'}
          </button>
        </form>
      </section>

      <section className="card">
        <h2 className="card__title">退出登录</h2>
        <p className="card__hint">退出后需要重新输入账号密码。</p>
        <button
          type="button"
          className="button button--ghost account-logout"
          data-testid="account-logout"
          onClick={onLogout}
        >
          退出登录
        </button>
      </section>
    </section>
  );
}
