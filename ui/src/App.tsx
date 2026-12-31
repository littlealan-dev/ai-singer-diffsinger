import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import MainApp from "./MainApp";
import LandingPage from "./landing/LandingPage";
import { ProtectedRoute } from "./components/ProtectedRoute";
import { MaintenanceGate } from "./components/MaintenanceGate";
import { BackendReadinessGate } from "./components/BackendReadinessGate";
import WaitlistConfirmed from "./WaitlistConfirmed";
import MarketingRedirect from "./MarketingRedirect";
import CookieBanner from "./components/CookieBanner";
import MaintenancePage from "./MaintenancePage";
import SharePage from "./share/SharePage";
import JobLinkPage from "./components/JobLinkPage";
import { MarketingOptInProcessor } from "./components/MarketingOptInProcessor";

export default function App() {
  return (
    <BrowserRouter>
      <CookieBanner />
      <MarketingOptInProcessor />
      <Routes>
        <Route path="/" element={<LandingPage />} />
        <Route
          path="/app"
          element={
            <ProtectedRoute>
              <BackendReadinessGate>
                <MaintenanceGate>
                  <MainApp />
                </MaintenanceGate>
              </BackendReadinessGate>
            </ProtectedRoute>
          }
        >
          {/* One studio for both addresses, so opening a Song never remounts it. */}
          <Route index element={null} />
          <Route path="song/:songId" element={null} />
        </Route>
        {/* A Sing All's email link: signs in if needed, then opens the job's Song. */}
        <Route
          path="/jobs/:jobId"
          element={
            <ProtectedRoute>
              <BackendReadinessGate>
                <JobLinkPage />
              </BackendReadinessGate>
            </ProtectedRoute>
          }
        />
        {/* The static demo is retired (DemoApp.tsx is kept); the studio has demo songs. */}
        <Route path="/demo/*" element={<Navigate to="/app" replace />} />
        {/* A shared Song: public, read-only, and never behind sign-in, readiness or maintenance. */}
        <Route path="/s/:token" element={<SharePage />} />
        <Route path="/maintenance" element={<MaintenancePage />} />
        <Route path="/waitlist/confirmed" element={<WaitlistConfirmed />} />
        {/* The legal pages' old addresses: the marketing site has the only copy. */}
        <Route path="/legal/terms" element={<MarketingRedirect path="/terms" />} />
        <Route path="/legal/privacy" element={<MarketingRedirect path="/privacy" />} />
      </Routes>
    </BrowserRouter>
  );
}
