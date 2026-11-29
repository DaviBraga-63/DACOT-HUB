import "@/App.css";
import { BrowserRouter, Routes, Route, Navigate } from "react-router-dom";
import { AuthProvider } from "@/context/AuthContext";
import { SupportNotificationsProvider } from "@/context/SupportNotifications";
import { ThemeProvider } from "@/context/ThemeContext";
import { Toaster } from "@/components/ui/sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import ProtectedRoute from "@/components/ProtectedRoute";
import { RestaurantRoute, StaffRoute } from "@/components/RoleRoute";
import AppLayout from "@/components/AppLayout";
import PortalLayout from "@/components/PortalLayout";
import Login from "@/pages/Login";
import ForgotPassword from "@/pages/ForgotPassword";
import ResetPassword from "@/pages/ResetPassword";
import OwnerContactConfirmation from "@/pages/OwnerContactConfirmation";
import Dashboard from "@/pages/Dashboard";
import Statistics from "@/pages/Statistics";
import FreshEntry from "@/pages/FreshEntry";
import Clientes from "@/pages/Clientes";
import ClienteNovo from "@/pages/ClienteNovo";
import ClienteDetalhes from "@/pages/ClienteDetalhes";
import Modulos from "@/pages/Modulos";
import ModuloPedidos from "@/pages/ModuloPedidos";
import Equipe from "@/pages/Equipe";
import Portal from "@/pages/Portal";
import PortalModulos from "@/pages/PortalModulos";
import PortalEquipe from "@/pages/PortalEquipe";
import WhatsAppPairing from "@/pages/WhatsAppPairing";
import { SupportCenter, SupportTicket } from "@/pages/SupportCenter";

export default function App() {
  return (
    <ThemeProvider>
      <div className="App">
        <BrowserRouter>
          <AuthProvider>
          <SupportNotificationsProvider>
          <TooltipProvider>
          <Routes>
            <Route path="/login" element={<Login />} />
            <Route path="/forgot-password" element={<ForgotPassword />} />
            <Route path="/reset-password" element={<ResetPassword />} />
            <Route path="/confirm-owner-email" element={<OwnerContactConfirmation channel="email" />} />
            <Route path="/confirm-owner-whatsapp" element={<OwnerContactConfirmation channel="whatsapp" />} />
            <Route path="/" element={<FreshEntry />} />
            <Route element={<ProtectedRoute><StaffRoute><AppLayout /></StaffRoute></ProtectedRoute>}>
              <Route path="/painel" element={<Dashboard />} />
              <Route path="/estatisticas" element={<Statistics />} />
              <Route path="/clientes" element={<Clientes />} />
              <Route path="/clientes/novo" element={<ClienteNovo />} />
              <Route path="/clientes/:id" element={<ClienteDetalhes />} />
              <Route path="/modulos" element={<Modulos />} />
              <Route path="/modulos/orders" element={<ModuloPedidos />} />
              <Route path="/equipe" element={<Equipe />} />
              <Route path="/integracao/whatsapp" element={<WhatsAppPairing />} />
              <Route path="/administracao/whatsapp" element={<WhatsAppPairing />} />
              <Route path="/suporte" element={<SupportCenter staff />} />
              <Route path="/suporte/:ticketId" element={<SupportTicket staff />} />
            </Route>
            <Route element={<ProtectedRoute><RestaurantRoute><PortalLayout /></RestaurantRoute></ProtectedRoute>}>
              <Route path="/portal" element={<Portal />} />
              <Route path="/portal/modulos" element={<PortalModulos />} />
              <Route path="/portal/equipe" element={<PortalEquipe />} />
              <Route path="/portal/suporte" element={<SupportCenter />} />
              <Route path="/portal/suporte/:ticketId" element={<SupportTicket />} />
            </Route>
            <Route path="*" element={<Navigate to="/login" replace />} />
          </Routes>
          <Toaster position="top-right" />
          </TooltipProvider>
          </SupportNotificationsProvider>
          </AuthProvider>
        </BrowserRouter>
      </div>
    </ThemeProvider>
  );
}
