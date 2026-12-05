import React, { useState, useEffect } from 'react';
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TablePagination,
  Paper,
  Box,
  Checkbox,
  IconButton,
  Tooltip,
  Button,
  Chip,
} from '@mui/material';
import FileDownloadIcon from '@mui/icons-material/FileDownload';
import ViewColumnIcon from '@mui/icons-material/ViewColumn';
import FilterListIcon from '@mui/icons-material/FilterList';
import { colors } from '../../theme/colors';
import StatusBadge from './StatusBadge';
import EmptyState from './EmptyState';
import LoadingSkeleton from './LoadingSkeleton';

export default function DataTable({
  columns = [],
  rows = [],
  loading = false,
  onRowClick,
  actionButtons,
  page: controlledPage,
  onPageChange: controlledOnPageChange,
  rowsPerPage: controlledRowsPerPage,
  onRowsPerPageChange: controlledOnRowsPerPageChange,
}) {
  const [selected, setSelected] = useState([]);
  const [internalPage, setInternalPage] = useState(0);
  const [internalRowsPerPage, setInternalRowsPerPage] = useState(10);

  const isControlled = controlledPage !== undefined;
  const rawPage = isControlled ? controlledPage : internalPage;
  const rowsPerPage = controlledRowsPerPage !== undefined ? controlledRowsPerPage : internalRowsPerPage;

  // PAGINATION FIX: Ensure page is always within valid bounds [0, maxPage]
  const maxPage = Math.max(0, Math.ceil(rows.length / rowsPerPage) - 1);
  const page = Math.min(Math.max(0, rawPage), maxPage);

  // Sync internal page if rows shrunk or changed out from under us
  useEffect(() => {
    if (!isControlled && rawPage > maxPage) {
      setInternalPage(maxPage);
    }
  }, [rows.length, rowsPerPage, rawPage, maxPage, isControlled]);

  const handlePageChange = (event, newPage) => {
    const targetPage = Math.max(0, Math.min(newPage, maxPage));
    if (isControlled && controlledOnPageChange) {
      controlledOnPageChange(event, targetPage);
    } else {
      setInternalPage(targetPage);
    }
  };

  const handleRowsPerPageChange = (event) => {
    const newRowsPerPage = parseInt(event.target.value, 10);
    if (isControlled && controlledOnRowsPerPageChange) {
      controlledOnRowsPerPageChange(event);
    } else {
      setInternalRowsPerPage(newRowsPerPage);
      setInternalPage(0);
    }
  };

  const handleSelectAll = (event) => {
    if (event.target.checked) {
      setSelected(rows.map((r) => r.id || r.lead_id));
    } else {
      setSelected([]);
    }
  };

  const handleSelectOne = (id) => {
    if (selected.includes(id)) {
      setSelected(selected.filter((item) => item !== id));
    } else {
      setSelected([...selected, id]);
    }
  };

  const handleExportCSV = () => {
    if (rows.length === 0) return;
    const headers = columns.map((c) => c.label).join(',');
    const csvRows = rows.map((r) =>
      columns.map((c) => JSON.stringify(r[c.field] || '')).join(',')
    );
    const blob = new Blob([[headers, ...csvRows].join('\n')], { type: 'text/csv' });
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `export_${Date.now()}.csv`;
    a.click();
  };

  if (loading) {
    return <LoadingSkeleton type="table" count={rowsPerPage} />;
  }

  const paginated = rows.slice(page * rowsPerPage, page * rowsPerPage + rowsPerPage);

  return (
    <Paper
      elevation={0}
      sx={{
        borderRadius: 3,
        overflow: 'hidden',
        border: `1px solid ${colors.borderGlow}`,
        bgcolor: colors.glassPaper,
        mb: 4,
      }}
    >
      {/* Table Toolbar */}
      <Box
        sx={{
          p: 2,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          borderBottom: `1px solid ${colors.borderGlow}`,
        }}
      >
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
          {selected.length > 0 && (
            <Chip
              label={`${selected.length} Selected`}
              color="primary"
              size="small"
              sx={{ fontWeight: 700 }}
            />
          )}
          {actionButtons}
        </Box>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
          <Tooltip title="Export to CSV">
            <IconButton size="small" onClick={handleExportCSV} sx={{ color: colors.textSecondary }}>
              <FileDownloadIcon fontSize="small" />
            </IconButton>
          </Tooltip>
        </Box>
      </Box>

      {/* Table Element */}
      <TableContainer sx={{ maxHeight: 600 }}>
        <Table stickyHeader size="small">
          <TableHead>
            <TableRow sx={{ '& th': { bgcolor: 'rgba(15, 23, 42, 0.95)', color: colors.textSecondary } }}>
              <TableCell padding="checkbox">
                <Checkbox
                  size="small"
                  indeterminate={selected.length > 0 && selected.length < rows.length}
                  checked={rows.length > 0 && selected.length === rows.length}
                  onChange={handleSelectAll}
                  sx={{ color: colors.textMuted }}
                />
              </TableCell>
              {columns.map((col) => (
                <TableCell key={col.field} align={col.align || 'left'} style={{ minWidth: col.minWidth }}>
                  {col.label}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {paginated.length === 0 ? (
              <TableRow>
                <TableCell colSpan={columns.length + 1} align="center" sx={{ py: 6 }}>
                  <EmptyState title="No Records Match Your Filters" description="Try clearing your search query or status filter." />
                </TableCell>
              </TableRow>
            ) : (
              paginated.map((row) => {
                const isSelected = selected.includes(row.id || row.lead_id);
                return (
                  <TableRow
                    hover
                    key={row.id || row.lead_id}
                    selected={isSelected}
                    onClick={() => onRowClick && onRowClick(row)}
                    sx={{
                      cursor: onRowClick ? 'pointer' : 'default',
                      transition: 'background-color 150ms ease',
                      '&:hover': { bgcolor: 'rgba(99, 102, 241, 0.06) !important' },
                    }}
                  >
                    <TableCell padding="checkbox" onClick={(e) => e.stopPropagation()}>
                      <Checkbox
                        size="small"
                        checked={isSelected}
                        onChange={() => handleSelectOne(row.id || row.lead_id)}
                        sx={{ color: colors.textMuted }}
                      />
                    </TableCell>
                    {columns.map((col) => (
                      <TableCell key={col.field} align={col.align || 'left'}>
                        {col.render ? col.render(row[col.field], row) : row[col.field] || '—'}
                      </TableCell>
                    ))}
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </TableContainer>

      <TablePagination
        rowsPerPageOptions={[5, 10, 25, 50]}
        component="div"
        count={rows.length}
        rowsPerPage={rowsPerPage}
        page={rows.length === 0 ? 0 : page}
        onPageChange={handlePageChange}
        onRowsPerPageChange={handleRowsPerPageChange}
        getItemAriaLabel={(type) => {
          if (type === 'first') return 'Go to first page';
          if (type === 'last') return 'Go to last page';
          if (type === 'next') return 'Next page';
          if (type === 'previous') return 'Previous page';
          return '';
        }}
        labelDisplayedRows={({ from, to, count }) =>
          `${count === 0 ? 0 : from}–${to} of ${count !== -1 ? count : `more than ${to}`}`
        }
        sx={{
          color: colors.textSecondary,
          '& .MuiTablePagination-actions button': {
            color: colors.primary.light,
            '&.Mui-disabled': {
              color: colors.textMuted,
              opacity: 0.35,
            },
          },
        }}
      />
    </Paper>
  );
}
