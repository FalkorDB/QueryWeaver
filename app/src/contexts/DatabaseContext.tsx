import React, { createContext, useContext, useState, useEffect, useRef } from 'react';
import { useAuth } from '@/contexts/AuthContext';
import { DatabaseService } from '@/services/database';
import type { Graph } from '@/types/api';

interface DatabaseContextType {
  graphs: Graph[];
  selectedGraph: Graph | null;
  isLoading: boolean;
  selectGraph: (graphId: string) => void;
  refreshGraphs: () => Promise<void>;
  uploadSchema: (file: File, databaseName?: string) => Promise<void>;
  deleteGraph: (graphId: string) => Promise<void>;
}

const DatabaseContext = createContext<DatabaseContextType | undefined>(undefined);

export const DatabaseProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [graphs, setGraphs] = useState<Graph[]>([]);
  const [selectedGraph, setSelectedGraph] = useState<Graph | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const { user, isLoading: authLoading } = useAuth();
  const userKey = user?.id ?? null;
  // Whose databases `graphs` holds: undefined until the first auth check lands.
  const graphsOwner = useRef<string | null | undefined>(undefined);
  // Bumped by every fetch. Only the newest may write its answer: a slower,
  // older request -- say the previous user's, still in flight at logout --
  // would otherwise land last and put their databases back on screen.
  const latestFetch = useRef(0);

  const fetchGraphs = async () => {
    const fetchId = ++latestFetch.current;
    const isCurrent = () => fetchId === latestFetch.current;
    try {
      setIsLoading(true);
      const fetchedGraphs = await DatabaseService.getGraphs();
      if (!isCurrent()) return;
      setGraphs(fetchedGraphs);

      // Auto-select first graph if none selected (using functional update to avoid stale closure)
      setSelectedGraph(current => {
        if (!current && fetchedGraphs.length > 0) {
          return fetchedGraphs[0];
        }
        return current;
      });
    } catch (error) {
      if (!isCurrent()) return;
      console.log('Backend not available - running in demo mode without saved databases');
      // Silently fail - this is expected when backend isn't running
      setGraphs([]);
    } finally {
      if (isCurrent()) setIsLoading(false);
    }
  };

  useEffect(() => {
    fetchGraphs();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []); // Only run on mount - fetchGraphs is stable

  // The list belongs to whoever is signed in. Email login and signup happen in
  // place, without the page reload an OAuth redirect gives, so a change of user
  // has to refetch here: otherwise a returning user keeps the empty anonymous
  // list until they reload, and a logout would leave the last user's databases
  // on screen. The first resolved user is the one the mount fetch already
  // loaded for, since both ride the same session cookie.
  useEffect(() => {
    if (authLoading) return;
    if (graphsOwner.current === undefined) {
      graphsOwner.current = userKey;
      return;
    }
    if (graphsOwner.current === userKey) return;

    graphsOwner.current = userKey;
    // Drop the previous user's list at once rather than leave it on screen
    // until the new one arrives.
    setGraphs([]);
    setSelectedGraph(null);
    fetchGraphs();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authLoading, userKey]);

  const selectGraph = (graphId: string) => {
    const graph = graphs.find(g => g.id === graphId);
    if (graph) {
      setSelectedGraph(graph);
    }
  };

  const uploadSchema = async (file: File, databaseName?: string) => {
    try {
      setIsLoading(true);
      await DatabaseService.uploadSchema({
        file,
        database_name: databaseName,
      });
      await fetchGraphs();
    } catch (error) {
      console.error('Failed to upload schema:', error);
      throw error;
    } finally {
      setIsLoading(false);
    }
  };

  const deleteGraph = async (graphId: string) => {
    try {
      setIsLoading(true);
      await DatabaseService.deleteGraph(graphId);
      
      // Clear selection if deleted graph was selected
      if (selectedGraph?.id === graphId) {
        setSelectedGraph(null);
      }
      
      await fetchGraphs();
    } catch (error) {
      console.error('Failed to delete graph:', error);
      throw error;
    } finally {
      setIsLoading(false);
    }
  };

  const value: DatabaseContextType = {
    graphs,
    selectedGraph,
    isLoading,
    selectGraph,
    refreshGraphs: fetchGraphs,
    uploadSchema,
    deleteGraph,
  };

  return <DatabaseContext.Provider value={value}>{children}</DatabaseContext.Provider>;
};

export const useDatabase = () => {
  const context = useContext(DatabaseContext);
  if (context === undefined) {
    throw new Error('useDatabase must be used within a DatabaseProvider');
  }
  return context;
};