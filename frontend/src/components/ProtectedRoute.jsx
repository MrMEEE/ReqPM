import { Navigate } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';

export const ProtectedRoute = ({ children }) => {
  const { user, loading, sessionError, retrySession, logout } = useAuth();

  if (loading) {
    return (
      <div className="min-h-screen flex items-center justify-center">
        <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-blue-500"></div>
      </div>
    );
  }

  if (sessionError) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gray-900 text-white">
        <div className="max-w-md p-8 text-center">
          <h1 className="text-xl font-semibold">Unable to connect to ReqPM</h1>
          <p className="mt-3 text-gray-400">
            Your session is saved. Try again when the service is available.
          </p>
          <div className="mt-6 flex justify-center gap-4">
            <button type="button" className="btn-primary" onClick={retrySession}>Try again</button>
            <button type="button" className="text-gray-300" onClick={logout}>Sign out</button>
          </div>
        </div>
      </div>
    );
  }

  if (!user) {
    return <Navigate to="/login" replace />;
  }

  return children;
};
