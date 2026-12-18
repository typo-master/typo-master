import { BrowserRouter, Routes, Route, Navigate } from "react-router-dom";
import { ConfigProvider } from "./config";
import { AuthProvider } from "./contexts/AuthContext";
import MainLayout from "./Layout";
import HomePage from "./pages/Home";
import WorkspacePage from "./pages/Workspace";
import SettingsPage from "./pages/Settings";
import IntegrationDocsPage from "./pages/IntegrationDocs";
import SandboxPage from "./pages/Sandbox";
import AuthCallbackPage from "./pages/AuthCallback";
import NotFoundPage from "./pages/NotFound";
import { PrivacyPage, TermsPage } from "./pages/Legal";

function App() {
  return (
    <ConfigProvider>
      <AuthProvider>
        <BrowserRouter>
          <Routes>
            <Route path="/" element={<MainLayout />}>
              <Route index element={<HomePage />} />
              <Route path="workspace" element={<Navigate to="/workspace/chat" replace />} />
              <Route path="workspace/:tab" element={<WorkspacePage />} />
              <Route path="settings" element={<SettingsPage />} />
              <Route path="sandbox" element={<SandboxPage />} />
              <Route path="docs" element={<IntegrationDocsPage />} />
              <Route path="privacy" element={<PrivacyPage />} />
              <Route path="terms" element={<TermsPage />} />
              <Route path="*" element={<NotFoundPage />} />
            </Route>
            <Route path="/auth/callback" element={<AuthCallbackPage />} />
          </Routes>
        </BrowserRouter>
      </AuthProvider>
    </ConfigProvider>
  );
}

export default App;
