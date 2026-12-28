import { useEffect, useState } from "react";
import { Outlet, Link, useLocation, useNavigate } from "react-router-dom";
import { Avatar, Dropdown, Button } from "antd";
import { GithubLogo, House, SquaresFour, BookOpen, GearSix, SignIn, SignOut, Robot, Sparkle, ShieldCheck } from "@phosphor-icons/react";
import { useConfig } from "./config";
import { useAuth } from "./contexts/AuthContext";
import LoginModal from "./components/LoginModal";
import "./design/app-shell.css";

const NAV = [
  { key: "/", label: "首页", icon: House },
  { key: "/workspace", label: "工作台", icon: SquaresFour },
  { key: "/sandbox", label: "沙箱", icon: ShieldCheck },
  { key: "/docs", label: "对接文档", icon: BookOpen },
  { key: "/settings", label: "设置", icon: GearSix },
];

function currentKey(pathname: string): string {
  if (pathname.startsWith("/workspace")) return "/workspace";
  if (pathname.startsWith("/sandbox")) return "/sandbox";
  if (pathname.startsWith("/settings")) return "/settings";
  if (pathname.startsWith("/docs")) return "/docs";
  if (pathname === "/" || pathname === "") return "/";
  // Legal pages and 404 don't map onto a nav item; nothing is highlighted.
  return "";
}

export default function MainLayout() {
  const location = useLocation();
  const nav = useNavigate();
  const { config } = useConfig();
  const { authenticated, user, logout } = useAuth();
  const [loginOpen, setLoginOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const active = currentKey(location.pathname);
  const isWorkspace = location.pathname.startsWith("/workspace");
  // Only the chat tab is a viewport-locked app surface; other workspace tabs
  // keep the natural page flow so their content can scroll the whole page.
  const isChatView = location.pathname === "/workspace/chat" || location.pathname === "/workspace";

  useEffect(() => {
    const handler = () => setLoginOpen(true);
    window.addEventListener("auth:unauthorized", handler);
    return () => window.removeEventListener("auth:unauthorized", handler);
  }, []);

  useEffect(() => setMenuOpen(false), [location.pathname]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setMenuOpen(false);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  return (
    <div className={`shell${isChatView ? " shell-shell-viewport" : ""}`}>
      <a href="#main" className="skip-link">跳到主内容</a>

      <header className="nav-wrap">
        <nav className="nav" aria-label="主导航">
          <Link to="/" className="nav-brand" aria-label="Typo Master 首页">
            <span className="nav-mark" aria-hidden="true">
              <Sparkle size={18} weight="fill" />
            </span>
            <span className="nav-wordmark">
              <span className="nav-name">Typo Master</span>
              <span className="nav-tag">Code quality, automated</span>
            </span>
          </Link>

          <div className="nav-links" role="menubar">
            {NAV.map((item) => {
              const Icon = item.icon;
              const isActive = active === item.key;
              return (
                <Link
                  key={item.key}
                  to={item.key}
                  role="menuitem"
                  aria-current={isActive ? "page" : undefined}
                  className={`nav-link${isActive ? " is-active" : ""}`}
                >
                  <Icon size={16} weight={isActive ? "fill" : "regular"} />
                  {item.label}
                </Link>
              );
            })}
          </div>

          <div className="nav-actions">
            <span className={`ai-pill${config.llm.enabled ? " on" : ""}`}>
              <span className="ai-dot" aria-hidden="true" />
              {config.llm.enabled ? "AI 已就绪" : "AI 未启用"}
            </span>
            <a
              className="icon-btn"
              href="https://github.com/cc11001100/typo-master"
              target="_blank"
              rel="noopener noreferrer"
              aria-label="在 GitHub 上查看"
            >
              <GithubLogo size={18} />
            </a>
            {authenticated && user ? (
              <Dropdown
                placement="bottomRight"
                menu={{
                  items: [
                    { key: "who", label: user.display_name || user.username, icon: <Robot size={16} />, disabled: true },
                    { type: "divider" as const },
                    { key: "settings", label: "设置（含每月额度 / 自己的 API Key）", icon: <GearSix size={16} /> },
                    { key: "logout", label: "退出登录", icon: <SignOut size={16} />, danger: true },
                    { key: "logout-revoke", label: "退出并撤销 GitHub 授权", icon: <SignOut size={16} />, danger: true },
                  ],
                  onClick: ({ key }) => {
                    if (key === "logout") logout();
                    else if (key === "logout-revoke") logout(true);
                    else if (key === "settings") nav(`/settings#llm`);
                  },
                }}
              >
                <button className="avatar-btn" aria-label="账号菜单">
                  <Avatar size={30} src={user.avatar_url}>{user.username?.[0]?.toUpperCase()}</Avatar>
                </button>
              </Dropdown>
            ) : (
              <Button size="middle" className="nav-login" icon={<SignIn size={16} />} onClick={() => setLoginOpen(true)}>
                登录
              </Button>
            )}
            <button
              className="menu-toggle"
              aria-label="展开导航"
              aria-expanded={menuOpen}
              onClick={() => setMenuOpen((v) => !v)}
            >
              <span className={`burger${menuOpen ? " open" : ""}`} aria-hidden="true">
                <i /><i /><i />
              </span>
            </button>
          </div>
        </nav>

        {menuOpen && (
          <div className="mobile-panel"  role="menu">
            {NAV.map((item, i) => {
              const Icon = item.icon;
              return (
                <Link
                  key={item.key}
                  to={item.key}
                  role="menuitem"
                  className={`mobile-link${active === item.key ? " is-active" : ""}`}
                  style={{ animationDelay: `${Math.min(i * 60, 400)}ms` }}
                >
                  <Icon size={18} />
                  {item.label}
                </Link>
              );
            })}
          </div>
        )}
      </header>

      <main id="main" className={`shell-main${isWorkspace ? " shell-main-flush" : ""}`}>
        <Outlet />
      </main>

      {!isWorkspace && (<footer className="site-footer">
        <div className="footer-top">
          <div className="footer-ident">
            <span className="footer-brand">
              <Sparkle size={14} weight="fill" /> Typo Master
            </span>
            <span className="footer-note">面向开源贡献的代码质量智能体</span>
          </div>
          <nav className="footer-nav" aria-label="页脚导航">
            <Link to="/docs" className="footer-link">对接文档</Link>
            <Link to="/settings" className="footer-link">设置</Link>
            <a className="footer-link" href="https://github.com/cc11001100/typo-master" target="_blank" rel="noopener noreferrer">
              GitHub
            </a>
            <Link to="/privacy" className="footer-link">隐私政策</Link>
            <Link to="/terms" className="footer-link">服务条款</Link>
          </nav>
        </div>
        <div className="footer-bottom">
          <span className="footer-copy">© 2026 Typo Master · 规则与数据留在本地</span>
        </div>
      </footer>)}

      <LoginModal open={loginOpen} onClose={() => setLoginOpen(false)} />
    </div>
  );
}
